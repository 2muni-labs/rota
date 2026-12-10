"""rota open on the workspace tmux socket (m-open-socket, ADR 0058)."""
# ruff: noqa: F811 - fixtures imported from test_cli are used as parameters

import os
import stat
from pathlib import Path

import pytest

from rota import cli
from rota.terminal import WORKSPACE_TMUX_CONF, PaneRecord, TmuxTerminal, save_record
from test_cli import (  # noqa: F401
    AGENTS_CONFIG,
    CLAUDE_BIN,
    OPEN_AGENTS_JSON,
    TARGET,
    USAGE,
    Call,
    Env,
    FakeTerminal,
    Terminals,
    env,
    openable,
    repo,
    rota,
    target,
    terminals,
    write,
)

pytestmark = pytest.mark.usefixtures("openable")

SESSION = f"rota-{TARGET}"
WORKSPACE_TABLE = (
    "[workspace]\n"
    'address = "100.101.102.103"\n'
    'host = "mac.tail1234.ts.net"\n'
    'cert_file = "/etc/rota/ws.crt"\n'
    'key_file = "/etc/rota/ws.key"\n'
)


def socket_path(env: Env) -> Path:
    return env.rota_home / "tmux" / "workspace.sock"


def workspace_mode(env: Env, terminals: Terminals) -> Path:
    write(env.rota_home / "config", AGENTS_CONFIG + WORKSPACE_TABLE)
    terminals.open_socket = socket_path(env)
    return socket_path(env)


def by_socket(terminals: Terminals, socket: Path | None) -> list[FakeTerminal]:
    return [terminal for terminal in terminals if terminal.socket == socket]


def open_env(env: Env) -> dict[str, str]:
    return {
        "ROTA_TARGET": TARGET,
        "ROTA_HUB": str(env.hub),
        "ROTA_HOME": str(env.rota_home),
    }


def main_argv(env: Env) -> list[str]:
    return [
        CLAUDE_BIN,
        "--model",
        "opus",
        "--settings",
        str(env.paths.root / "claude-settings.json"),
        "--append-system-prompt-file",
        str(env.hub / "config" / "main.md"),
        "--agents",
        OPEN_AGENTS_JSON,
        "--remote-control",
    ]


# workspace mode


def test_workspace_mode_opens_on_the_dedicated_socket_without_panels(
    rota: Call, env: Env, repo: Path, terminals: Terminals
) -> None:
    socket = workspace_mode(env, terminals)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["opened"] is True
    assert data["respawned"] is False
    assert data["warnings"] == []
    [chosen] = by_socket(terminals, socket)
    assert chosen.session == SESSION
    assert chosen.calls == [
        ("has_session",),
        ("open", repo, open_env(env), main_argv(env), "main"),
    ]
    assert [t.calls for t in by_socket(terminals, None)] == [[("has_session",)]]
    assert {t.socket for t in terminals} == {socket, None}
    directory = socket.parent
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert cli._start_selfcheck == [  # type: ignore[comparison-overlap]
        {"args": (env.rota_home, env.hub)}
    ]


def test_workspace_mode_refuses_while_the_default_socket_has_the_session(
    rota: Call, env: Env, terminals: Terminals
) -> None:
    workspace_mode(env, terminals)
    terminals.other_sockets.add(None)
    code, data = rota("open", TARGET, unchecked=True)
    assert code == USAGE, data
    assert data["ok"] is False
    assert data["error"] == "socket_conflict"
    assert data["session"] == SESSION
    assert data["socket"] == "default"
    assert isinstance(data["message"], str) and data["message"]
    assert not any(
        call[0] in {"open", "respawn", "split", "has_session"}
        for t in by_socket(terminals, socket_path(env))
        for call in t.calls
    )


def test_workspace_mode_resume_refuses_while_the_default_socket_has_the_session(
    rota: Call, env: Env, terminals: Terminals
) -> None:
    write(env.paths.root / "handoff.md", "# 인계\n")
    workspace_mode(env, terminals)
    terminals.options["exists"] = True
    terminals.other_sockets.add(None)
    code, data = rota("open", TARGET, "--resume", "--no-attach", unchecked=True)
    assert code == USAGE, data
    assert data["error"] == "socket_conflict"
    assert data["socket"] == "default"
    assert not any(
        call[0] in {"open", "respawn", "split"} for t in terminals for call in t.calls
    )


def test_workspace_mode_resume_respawns_on_the_dedicated_socket(
    rota: Call, env: Env, repo: Path, terminals: Terminals
) -> None:
    write(env.paths.root / "handoff.md", "# 인계\n")
    socket = workspace_mode(env, terminals)
    terminals.options["exists"] = True
    code, data = rota("open", TARGET, "--resume", "--no-attach")
    assert code == 0, data
    assert data["respawned"] is True
    [chosen] = by_socket(terminals, socket)
    assert [call[0] for call in chosen.calls] == ["has_session", "respawn"]
    assert all(
        call == ("has_session",) for t in by_socket(terminals, None) for call in t.calls
    )


def test_workspace_mode_reattaches_with_a_new_client_without_tmux(
    rota: Call,
    env: Env,
    terminals: Terminals,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    socket = workspace_mode(env, terminals)
    terminals.options["exists"] = True
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setenv("TMUX", "/private/tmp/tmux-501/default,1,0")
    monkeypatch.setenv("ROTA_PROBE", "kept")
    execs: list[tuple[str, list[str], dict[str, str]]] = []

    def execvpe(file: str, argv: list[str], environ: dict[str, str]) -> None:
        execs.append((file, list(argv), dict(environ)))

    def execvp(file: str, argv: list[str]) -> None:
        raise AssertionError("workspace mode must not exec with the inherited TMUX")

    monkeypatch.setattr(os, "execvpe", execvpe)
    monkeypatch.setattr(os, "execvp", execvp)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["attach"] is True
    [chosen] = by_socket(terminals, socket)
    [(file, argv, environ)] = execs
    assert argv == chosen.attach_argv({})
    assert file == argv[0]
    assert "TMUX" not in environ
    assert environ["ROTA_PROBE"] == "kept"


# default mode


def test_default_mode_opens_on_the_default_socket_with_panels(
    rota: Call, env: Env, terminals: Terminals
) -> None:
    code, data = rota("open", TARGET)
    assert code == 0, data
    [terminal] = terminals
    assert terminal.socket is None
    assert [call[0] for call in terminal.calls] == [
        "has_session",
        "open",
        "split",
        "split",
    ]
    assert len(terminal.calls[1]) == 4
    assert not (env.rota_home / "tmux").exists()


def test_default_mode_refuses_while_the_workspace_socket_has_the_session(
    rota: Call, env: Env, terminals: Terminals
) -> None:
    socket = socket_path(env)
    write(socket, "")
    terminals.other_sockets.add(socket)
    code, data = rota("open", TARGET, unchecked=True)
    assert code == USAGE, data
    assert data["error"] == "socket_conflict"
    assert data["session"] == SESSION
    assert data["socket"] == "workspace"
    assert not any(
        call[0] in {"open", "respawn", "split"} for t in terminals for call in t.calls
    )


def test_default_mode_opens_when_the_workspace_socket_has_no_session(
    rota: Call, env: Env, terminals: Terminals
) -> None:
    socket = socket_path(env)
    write(socket, "")
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["opened"] is True
    [probe] = by_socket(terminals, socket)
    assert probe.calls == [("has_session",)]
    [chosen] = by_socket(terminals, None)
    assert [call[0] for call in chosen.calls][:2] == ["has_session", "open"]


# factories


def test_the_socket_terminal_factory(tmp_path: Path) -> None:
    record = tmp_path / "terminal.json"
    socket = tmp_path / "tmux" / "workspace.sock"
    dedicated = cli._socket_terminal("rota-x", record, socket)
    assert isinstance(dedicated, TmuxTerminal)
    assert dedicated.session == "rota-x"
    assert dedicated.record == record
    assert dedicated.socket == socket
    assert dedicated.config_file == WORKSPACE_TMUX_CONF
    default = cli._socket_terminal("rota-x", record, None)
    assert default.socket is None
    assert default.config_file is None


def test_the_terminal_factory_follows_the_record(tmp_path: Path) -> None:
    record = tmp_path / "terminal.json"
    socket = tmp_path / "tmux" / "workspace.sock"
    save_record(record, PaneRecord("rota-x", "%1", (), str(socket)))
    terminal = cli._terminal("rota-x", record)
    assert isinstance(terminal, TmuxTerminal)
    assert terminal.socket == socket
    assert terminal.config_file is None
