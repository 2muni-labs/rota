"""rota workspace serve: exec the workspace server (m-ws-server, ADR 0055)."""
# ruff: noqa: F811 - fixtures imported from test_cli are used as parameters

import os
import sys
from pathlib import Path

import pytest

from rota import config
from test_cli import Call, Env, env, rota  # noqa: F401

ADDRESS = "100.101.102.103"
HOST = "mac.tail1234.ts.net"


class Exec(Exception):
    """Raised by the fake os.execv so that the command stops where exec would."""


def write_config(env: Env, body: str) -> None:
    path = config.config_path(env.rota_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


WORKSPACE = f"""
[workspace]
address = "{ADDRESS}"
host = "{HOST}"
port = 9443
cert_file = "/etc/rota/ws.crt"
key_file = "/etc/rota/ws.key"
allow_list = "/var/rota/devices.json"
"""


@pytest.fixture
def execs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    calls: list[tuple[str, list[str]]] = []

    def execv(path: str, argv: list[str]) -> None:
        calls.append((path, list(argv)))
        raise Exec

    monkeypatch.setattr(os, "execv", execv)
    return calls


def test_serve_execs_the_server_module_with_the_settings(
    rota: Call, env: Env, execs: list[tuple[str, list[str]]]
) -> None:
    write_config(env, WORKSPACE)
    rota("workspace", "serve", unchecked=True)
    assert execs == [
        (
            sys.executable,
            [
                sys.executable,
                "-m",
                "rota.workspace",
                "--address",
                ADDRESS,
                "--port",
                "9443",
                "--host",
                HOST,
                "--cert-file",
                "/etc/rota/ws.crt",
                "--key-file",
                "/etc/rota/ws.key",
                "--allow-list",
                "/var/rota/devices.json",
            ],
        )
    ]


def test_serve_passes_the_defaults(
    rota: Call, env: Env, execs: list[tuple[str, list[str]]]
) -> None:
    write_config(
        env,
        f"""
[workspace]
address = "{ADDRESS}"
host = "{HOST}"
cert_file = "/etc/rota/ws.crt"
key_file = "/etc/rota/ws.key"
""",
    )
    rota("workspace", "serve", unchecked=True)
    (_, argv) = execs[0]
    assert argv[argv.index("--port") + 1] == "8443"
    assert argv[argv.index("--allow-list") + 1] == str(
        env.rota_home / "workspace" / "devices.json"
    )


def test_serve_without_the_table_is_refused(
    rota: Call, env: Env, execs: list[tuple[str, list[str]]]
) -> None:
    write_config(env, "retention_days = 30\n")
    code, out = rota("workspace", "serve", unchecked=True)
    assert code == 64
    assert out["ok"] is False
    assert out["error"] == "refused"
    assert "[workspace]" in str(out["message"])
    assert execs == []


def test_serve_without_a_config_file_is_refused(
    rota: Call, env: Env, execs: list[tuple[str, list[str]]]
) -> None:
    code, out = rota("workspace", "serve", unchecked=True)
    assert code == 64
    assert out["error"] == "refused"
    assert execs == []


def test_serve_with_a_bad_table_is_refused(
    rota: Call, env: Env, execs: list[tuple[str, list[str]]]
) -> None:
    write_config(env, WORKSPACE.replace(ADDRESS, "0.0.0.0"))
    code, out = rota("workspace", "serve", unchecked=True)
    assert code == 64
    assert out["error"] == "refused"
    assert execs == []


def test_an_exec_failure_is_an_internal_error(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(env, WORKSPACE)
    calls: list[str] = []

    def execv(path: str, argv: list[str]) -> None:
        calls.append(path)
        raise PermissionError("not allowed")

    monkeypatch.setattr(os, "execv", execv)
    code, out = rota("workspace", "serve", unchecked=True)
    assert calls == [sys.executable]
    assert code == 70
    assert out["ok"] is False


@pytest.mark.parametrize("args", [("workspace",), ("workspace", "start")])
def test_workspace_needs_the_serve_subcommand(
    rota: Call, env: Env, execs: list[tuple[str, list[str]]], args: tuple[str, ...]
) -> None:
    write_config(env, WORKSPACE)
    code, out = rota(*args, unchecked=True)
    assert code == 64
    assert out["error"] == "usage"
    assert execs == []


def test_serve_takes_no_arguments(
    rota: Call, env: Env, execs: list[tuple[str, list[str]]]
) -> None:
    write_config(env, WORKSPACE)
    code, out = rota("workspace", "serve", "--port", "1", unchecked=True)
    assert code == 64
    assert out["error"] == "usage"
    assert execs == []


def test_the_module_rota_workspace_runs_main() -> None:
    """python -m rota.workspace is the __main__ module of the package."""
    source = (
        Path(__file__).resolve().parents[2] / "src" / "rota" / "workspace"
    ) / "__main__.py"
    text = source.read_text(encoding="utf-8")
    assert 'if __name__ == "__main__":\n    sys.exit(main())' in text
