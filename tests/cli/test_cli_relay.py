"""rota relay serve and run, and the status body (m-relay-core, m-relay-profile)."""
# ruff: noqa: F811 - fixtures imported from test_cli are used as parameters

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rota import cli, config, relay, sandbox, selfcheck, store, versions
from rota.models import TaskState
from test_cli import (  # noqa: F401
    TARGET,
    USAGE,
    Call,
    Env,
    add_args,
    assert_error,
    env,
    insert,
    repo,
    rota,
)


def without_elapsed(data: dict[str, object]) -> dict[str, object]:
    copy = json.loads(json.dumps(data))
    for row in copy["tasks"]:
        row.pop("elapsed_sec")
    return copy


def test_rota_status_without_a_target_equals_the_relay_body(
    rota: Call, env: Env
) -> None:
    insert(env, "a", TaskState.PREPARED)
    insert(env, "b", TaskState.PREPARED, target="other")
    code, data = rota("status")
    assert code == 0, data
    with closing(relay.open_readonly(config.state_db_path(env.rota_home))) as conn:
        body = relay.status_body(conn, now=datetime.now(UTC))
    expected = json.loads(json.dumps(relay.wrap("status", body)))
    assert without_elapsed(data) == without_elapsed(expected)
    assert [row["id"] for row in data["tasks"]] == ["a", "b"]  # type: ignore[index]


def test_rota_status_with_a_target_still_filters(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env, "a", TaskState.PREPARED)
    insert(env, "b", TaskState.PREPARED, target="other")
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("status")
    assert code == 0, data
    assert [row["id"] for row in data["tasks"]] == ["a"]  # type: ignore[index]


class Captured:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []


def fake_run(captured: Captured):  # type: ignore[no-untyped-def]
    async def run(
        directory: Path,
        server: relay.RelayServer,
        watcher: relay.Watcher,
        **kwargs: object,
    ) -> None:
        messages = watcher.prime()
        captured.calls.append(
            {
                "directory": directory,
                "server": server,
                "messages": messages,
                "kwargs": kwargs,
            }
        )

    return run


def test_relay_run_wires_the_relay(
    rota: Call, env: Env, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert rota(*add_args(repo))[0] == 0
    insert(env, "a", TaskState.PREPARED)
    insert(env, "b", TaskState.PREPARED, target="other")
    monkeypatch.setenv("ROTA_TARGET", TARGET)  # the relay still serves every target
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    code, data = rota("relay", "run", unchecked=True)
    assert (code, data) == (0, {"ok": True})
    [call] = captured.calls
    directory = relay.relay_dir(env.rota_home)
    assert call["directory"] == directory
    assert directory.is_dir()
    generation = int((directory / relay.GENERATION_FILE).read_text())
    assert generation >= int(datetime.now(UTC).timestamp()) - 60
    kinds = [(m["kind"], m.get("key")) for m in call["messages"]]  # type: ignore[union-attr]
    assert kinds[:3] == [
        ("status", None),
        ("doctor_checks", None),
        ("show", f"{TARGET}/a"),
    ]
    assert ("roadmap", TARGET) in kinds
    assert kinds[-1] == ("versions", None)
    roadmap_data = [
        m["data"]
        for m in call["messages"]
        if m["kind"] == "roadmap"  # type: ignore[union-attr]
    ][0]
    assert roadmap_data["schema_version"] == 1
    assert roadmap_data["ok"] is False and roadmap_data["error"] == "no_roadmap"


def test_relay_run_needs_a_new_generation_each_start(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    directory = relay.relay_dir(env.rota_home)
    directory.mkdir(mode=0o700)
    (directory / relay.GENERATION_FILE).write_text("99999999999")
    assert rota("relay", "run", unchecked=True)[0] == 0
    assert int((directory / relay.GENERATION_FILE).read_text()) == 100000000000


def test_relay_run_refuses_a_bad_relay_directory(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    relay.relay_dir(env.rota_home).write_text("not a directory")
    assert_error(rota("relay", "run", unchecked=True), 64, "refused")
    assert captured.calls == []


def test_relay_run_refuses_another_schema(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = config.state_db_path(env.rota_home)
    with closing(store.connect(path)):
        pass
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {len(store.MIGRATIONS) + 1}")
    conn.close()
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    assert_error(rota("relay", "run", unchecked=True), 64, "refused")
    assert captured.calls == []


def test_relay_run_needs_the_hub(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROTA_HUB")
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    code, data = rota("relay", "run", unchecked=True)
    assert (code, data["ok"], data["error"]) == (USAGE, False, "usage")
    assert "ROTA_HUB" in str(data["message"])
    assert captured.calls == []


def test_relay_run_is_not_a_contract_command(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    monkeypatch.setattr(relay, "run", fake_run(Captured()))
    assert rota("relay", "run", unchecked=True) == (0, {"ok": True})


# --- rota relay run: the inside of the sandbox (m-relay-profile) -----------------


def capture_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def build_report(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {"ok": True, "schema_version": 2}

    monkeypatch.setattr(versions, "build_report", build_report)
    return calls


def test_relay_run_takes_the_agent_paths_from_its_arguments(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    # A broken config proves that the relay never reads it.
    config.config_path(env.rota_home).write_text("not toml [", encoding="utf-8")
    calls = capture_versions(monkeypatch)
    monkeypatch.setattr(relay, "run", fake_run(Captured()))
    code, data = rota(
        "relay",
        "run",
        "--claude",
        "/opt/claude/bin/claude",
        "--tmux",
        "/opt/local/bin/tmux",
        unchecked=True,
    )
    assert (code, data) == (0, {"ok": True})
    assert [(c["claude_path"], c["tmux_path"]) for c in calls] == [
        (Path("/opt/claude/bin/claude"), Path("/opt/local/bin/tmux"))
    ]


def test_relay_run_without_agent_paths_looks_nothing_up(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    config.config_path(env.rota_home).write_text("not toml [", encoding="utf-8")
    calls = capture_versions(monkeypatch)

    def which(*args: object, **kwargs: object) -> None:
        raise AssertionError("relay run must not search PATH")

    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(relay, "run", fake_run(Captured()))
    assert rota("relay", "run", unchecked=True) == (0, {"ok": True})
    assert [(c["claude_path"], c["tmux_path"]) for c in calls] == [(None, None)]


# --- rota relay serve: the supervisor outside the sandbox (m-relay-profile) -------


SANDBOX_EXE = "/fake/sandbox-exec"
RBOX = sandbox.RelaySandbox(
    python_exe=Path("/py/bin/python"),
    python_real=Path("/py/real/python3.14"),
    python_env=Path("/py"),
    python_base=Path("/py/base"),
    package=Path("/py/lib/site-packages"),
    hub=Path("/src/rota"),
    repos=(Path("/src/rota"),),
    runtime_dirs=(Path("/home/u/.rota/rota"),),
    state_db=Path("/home/u/.rota/state.db"),
    version_files=(),
    relay_dir=Path("/home/u/.rota/relay"),
    config_file=Path("/home/u/.rota/config"),
    secrets_dir=Path("/home/u/.rota/secrets"),
    clt=None,
    claude=Path("/opt/claude/bin/claude"),
    claude_real=Path("/opt/claude/versions/2.1.337"),
    tmux=Path("/opt/local/bin/tmux"),
    tmux_real=Path("/opt/local/bin/tmux"),
    tmux_prefix=Path("/opt/local"),
)


class Child:
    """A fake Popen for the sandboxed relay; records what the supervisor did."""

    instances: list[Child] = []
    stdout_text = '{"ok": true}\n'
    exit_code = 0
    state_db: Path | None = None

    def __init__(self, argv: list[str], **kwargs: object) -> None:
        self.argv = list(argv)
        self.kwargs = kwargs
        self.signals: list[int] = []
        self.sidecars: tuple[bool, bool] | None = None
        self.returncode: int | None = None
        Child.instances.append(self)

    def send_signal(self, number: int) -> None:
        self.signals.append(number)

    def communicate(self, *args: object, **kwargs: object) -> tuple[str, None]:
        if Child.state_db is not None:
            self.sidecars = (
                Path(f"{Child.state_db}-wal").exists(),
                Path(f"{Child.state_db}-shm").exists(),
            )
        # The supervisor forwards these two signals while it waits.
        for number in (signal.SIGTERM, signal.SIGINT):
            handler = signal.getsignal(number)
            assert callable(handler), number
            handler(number, None)
        self.returncode = Child.exit_code
        return Child.stdout_text, None


@pytest.fixture
def child(env: Env, monkeypatch: pytest.MonkeyPatch) -> type[Child]:
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    Child.instances = []
    Child.stdout_text = '{"ok": true}\n'
    Child.exit_code = 0
    Child.state_db = config.state_db_path(env.rota_home)
    calls: list[dict[str, object]] = []

    def relay_sandbox(**kwargs: object) -> sandbox.RelaySandbox:
        calls.append(kwargs)
        return RBOX

    monkeypatch.setattr(sandbox, "relay_sandbox", relay_sandbox)
    monkeypatch.setattr(sandbox, "executable", lambda *a: SANDBOX_EXE)
    monkeypatch.setattr(subprocess, "Popen", Child)
    Child.boxes = calls  # type: ignore[attr-defined]
    return Child


def test_relay_serve_runs_the_relay_as_a_sandboxed_child(
    rota: Call, env: Env, child: type[Child]
) -> None:
    config.config_path(env.rota_home).write_text(
        '[agents]\nclaude = "/opt/claude/bin/claude"\n', encoding="utf-8"
    )
    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    assert rota("relay", "serve", unchecked=True) == (0, {"ok": True})
    targets = config.load_targets(Path(os.environ["ROTA_HUB"]) / "targets.toml")
    assert child.boxes == [  # type: ignore[attr-defined]
        {
            "rota_home": env.rota_home,
            "hub": Path(os.environ["ROTA_HUB"]),
            "targets": {name: target.path for name, target in targets.items()},
            "state_db": config.state_db_path(env.rota_home),
            "version_files": [
                selfcheck.agents_state_path(env.rota_home),
                env.rota_home / "latest.json",
            ],
            "relay_dir": relay.relay_dir(env.rota_home),
            "config_file": config.config_path(env.rota_home),
            "claude": Path("/opt/claude/bin/claude"),
        }
    ]
    inner = [
        sys.executable,
        "-I",
        "-m",
        "rota.cli",
        "relay",
        "run",
        "--claude",
        "/opt/claude/bin/claude",
        "--tmux",
        "/opt/local/bin/tmux",
    ]
    [proc] = child.instances
    assert proc.argv == sandbox.wrap_relay(inner, RBOX, executable=SANDBOX_EXE)
    assert proc.kwargs == {
        "env": {**os.environ, **sandbox.RELAY_GIT_ENV},
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "text": True,
    }
    # The holder was open while the child ran: both sidecars existed.
    assert proc.sidecars == (True, True)
    assert proc.signals == [signal.SIGTERM, signal.SIGINT]
    after = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    assert after == before
    assert not relay.relay_dir(env.rota_home).exists()  # nothing ran outside


def test_relay_serve_leaves_out_missing_agents(
    rota: Call, child: type[Child], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = dataclasses.replace(
        RBOX, claude=None, claude_real=None, tmux=None, tmux_real=None, tmux_prefix=None
    )
    monkeypatch.setattr(sandbox, "relay_sandbox", lambda **kwargs: bare)
    assert rota("relay", "serve", unchecked=True)[0] == 0
    inner = [sys.executable, "-I", "-m", "rota.cli", "relay", "run"]
    assert child.instances[0].argv == sandbox.wrap_relay(
        inner, bare, executable=SANDBOX_EXE
    )


def test_relay_serve_passes_on_the_childs_refusal(
    rota: Call, child: type[Child]
) -> None:
    refusal = {
        "ok": False,
        "error": "refused",
        "message": "중계기 소켓 디렉터리가 디렉터리가 아닙니다",
    }
    child.stdout_text = "noise\n" + json.dumps(refusal, ensure_ascii=False) + "\n\n"
    child.exit_code = 64
    assert rota("relay", "serve", unchecked=True) == (64, refusal)


@pytest.mark.parametrize(
    ("text", "code"),
    [("", 0), ("not json\n", 1), ("[1]\n", 0), ('{"ok": true}\n', -15)],
    ids=["empty", "garbage", "not-an-object", "killed"],
)
def test_relay_serve_reports_an_unreadable_child(
    rota: Call, child: type[Child], text: str, code: int
) -> None:
    child.stdout_text = text
    child.exit_code = code
    result = rota("relay", "serve", unchecked=True)
    assert_error(result, 70, "internal")
    assert "중계기의 결과를 읽지 못했습니다" in str(result[1]["message"])
    assert f"exit {code}" in str(result[1]["message"])


def test_relay_serve_refuses_when_the_sandbox_cannot_be_prepared(
    rota: Call, child: type[Child], monkeypatch: pytest.MonkeyPatch
) -> None:
    def relay_sandbox(**kwargs: object) -> sandbox.RelaySandbox:
        raise sandbox.SandboxError("tmux의 절대 경로를 찾지 못했습니다")

    monkeypatch.setattr(sandbox, "relay_sandbox", relay_sandbox)
    code, data = rota("relay", "serve", unchecked=True)
    assert_error((code, data), 64, "refused")
    assert "중계기 샌드박스를 준비하지 못했습니다" in str(data["message"])
    assert child.instances == []


def test_relay_serve_refuses_a_database_of_another_schema(
    rota: Call, env: Env, child: type[Child]
) -> None:
    conn = sqlite3.connect(config.state_db_path(env.rota_home))
    conn.execute(f"PRAGMA user_version = {len(store.MIGRATIONS) + 1}")
    conn.close()
    assert_error(rota("relay", "serve", unchecked=True), 64, "refused")
    assert child.instances == []


def test_relay_serve_reports_a_child_that_cannot_start(
    rota: Call, child: type[Child], monkeypatch: pytest.MonkeyPatch
) -> None:
    def popen(argv: list[str], **kwargs: object) -> None:
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(subprocess, "Popen", popen)
    code, data = rota("relay", "serve", unchecked=True)
    assert_error((code, data), 70, "internal")
    assert "중계기를 실행하지 못했습니다" in str(data["message"])


def test_relay_serve_needs_the_hub_too(
    rota: Call, child: type[Child], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROTA_HUB")
    code, data = rota("relay", "serve", unchecked=True)
    assert (code, data["ok"], data["error"]) == (USAGE, False, "usage")
    assert child.instances == []


def test_the_cli_module_runs_as_a_script() -> None:
    source = Path(cli.__file__).read_text(encoding="utf-8")
    assert source.rstrip().endswith('if __name__ == "__main__":\n    sys.exit(main())')
