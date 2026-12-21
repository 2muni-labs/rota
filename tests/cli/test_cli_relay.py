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

from rota import cli, config, relay, roadmap, sandbox, selfcheck, store, versions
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
    # The relay profile allows no codex binary, so its installed version is unknown.
    assert [c["codex_path"] for c in calls] == [None]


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


DEV_GIT = "/Applications/Xcode.app/Contents/Developer/usr/bin/git"


def capture_roadmaps(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def build_report(conn: object, **kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        raise roadmap.RoadmapError("no_ref", "fake")

    monkeypatch.setattr(roadmap, "build_report", build_report)
    return calls


def test_relay_run_passes_the_git_path_on(
    rota: Call, env: Env, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The relay runs git from the developer directory, not the xcrun shim (#972).
    assert rota(*add_args(repo))[0] == 0
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    versions_calls = capture_versions(monkeypatch)
    roadmap_calls = capture_roadmaps(monkeypatch)
    monkeypatch.setattr(relay, "run", fake_run(Captured()))
    code, data = rota("relay", "run", "--git", DEV_GIT, unchecked=True)
    assert (code, data) == (0, {"ok": True})
    assert [c["git"] for c in versions_calls] == [DEV_GIT]
    assert roadmap_calls and [c["git"] for c in roadmap_calls] == [DEV_GIT] * len(
        roadmap_calls
    )


def test_relay_run_without_a_git_path_keeps_the_default(
    rota: Call, env: Env, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert rota(*add_args(repo))[0] == 0
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    versions_calls = capture_versions(monkeypatch)
    roadmap_calls = capture_roadmaps(monkeypatch)
    monkeypatch.setattr(relay, "run", fake_run(Captured()))
    assert rota("relay", "run", unchecked=True) == (0, {"ok": True})
    assert len(versions_calls) == 1 and "git" not in versions_calls[0]
    assert roadmap_calls and all("git" not in c for c in roadmap_calls)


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
    # Signals that reach the supervisor while it waits for the child.
    deliver: tuple[int, ...] = ()
    # Signals that reach the supervisor while Popen is still starting the child.
    deliver_at_start: tuple[int, ...] = ()
    handlers_at_start: list[object] = []

    def __init__(self, argv: list[str], **kwargs: object) -> None:
        self.argv = list(argv)
        self.kwargs = kwargs
        self.signals: list[int] = []
        self.sidecars: tuple[bool, bool] | None = None
        self.returncode: int | None = None
        Child.instances.append(self)
        Child.handlers_at_start = [
            signal.getsignal(signal.SIGTERM),
            signal.getsignal(signal.SIGINT),
        ]
        for number in Child.deliver_at_start:
            handler = signal.getsignal(number)
            assert callable(handler), number
            handler(number, None)

    def send_signal(self, number: int) -> None:
        self.signals.append(number)

    def communicate(self, *args: object, **kwargs: object) -> tuple[str, None]:
        if Child.state_db is not None:
            self.sidecars = (
                Path(f"{Child.state_db}-wal").exists(),
                Path(f"{Child.state_db}-shm").exists(),
            )
        # The supervisor forwards SIGTERM and SIGINT while it waits.
        for number in Child.deliver:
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
    Child.deliver = ()
    Child.deliver_at_start = ()
    Child.handlers_at_start = []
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
    assert proc.signals == []
    after = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    assert after == before
    assert not relay.relay_dir(env.rota_home).exists()  # nothing ran outside


# --- the supervisor's signals (m-relay-service) -----------------------------------
# launchd starts the agent again only after an unsuccessful exit (measured on
# macOS 15.8.3: 143 after launchctl kill TERM is started again, 0 is not).


@pytest.mark.parametrize(
    ("deliver", "code"),
    [
        ((signal.SIGTERM,), 143),
        ((signal.SIGINT,), 130),
        ((signal.SIGTERM, signal.SIGINT), 143),
        ((signal.SIGINT, signal.SIGTERM), 130),
    ],
    ids=["term", "int", "term-then-int", "int-then-term"],
)
def test_relay_serve_ends_with_128_plus_the_first_signal(
    rota: Call, child: type[Child], deliver: tuple[int, ...], code: int
) -> None:
    child.deliver = deliver
    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    assert rota("relay", "serve", unchecked=True) == (code, {"ok": True})
    [proc] = child.instances
    assert proc.signals == list(deliver)
    after = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    assert after == before


def test_a_signal_outranks_the_childs_own_exit_code(
    rota: Call, child: type[Child]
) -> None:
    refusal = {"ok": False, "error": "refused", "message": "거부"}
    child.stdout_text = json.dumps(refusal, ensure_ascii=False) + "\n"
    child.exit_code = 64
    child.deliver = (signal.SIGTERM,)
    assert rota("relay", "serve", unchecked=True) == (143, refusal)


def test_a_signal_with_an_unreadable_child_keeps_the_signal_code(
    rota: Call, child: type[Child]
) -> None:
    child.stdout_text = ""
    child.exit_code = -15
    child.deliver = (signal.SIGTERM,)
    code, data = rota("relay", "serve", unchecked=True)
    assert code == 143
    assert (data["ok"], data["error"]) == (False, "internal")
    assert "중계기의 결과를 읽지 못했습니다" in str(data["message"])
    assert "exit -15" in str(data["message"])


def test_the_handlers_are_in_place_before_the_child_starts(
    rota: Call, child: type[Child]
) -> None:
    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    assert rota("relay", "serve", unchecked=True) == (0, {"ok": True})
    term, interrupt = child.handlers_at_start
    assert callable(term) and term is not before[0]
    assert callable(interrupt) and interrupt is not before[1]


@pytest.mark.parametrize(
    "deliver",
    [(signal.SIGTERM,), (signal.SIGINT, signal.SIGTERM)],
    ids=["term", "int-then-term"],
)
def test_a_signal_while_the_child_starts_still_reaches_it(
    rota: Call, child: type[Child], deliver: tuple[int, ...]
) -> None:
    child.deliver_at_start = deliver
    code, data = rota("relay", "serve", unchecked=True)
    assert (code, data) == (128 + deliver[0], {"ok": True})
    [proc] = child.instances
    # Sent once the child exists, in the order the supervisor received them.
    assert proc.signals == list(deliver)


def test_a_signal_before_and_while_waiting_is_sent_in_order(
    rota: Call, child: type[Child]
) -> None:
    child.deliver_at_start = (signal.SIGTERM,)
    child.deliver = (signal.SIGINT,)
    assert rota("relay", "serve", unchecked=True) == (143, {"ok": True})
    assert child.instances[0].signals == [signal.SIGTERM, signal.SIGINT]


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


@pytest.mark.parametrize(
    "developer",
    [
        "/Library/Developer/CommandLineTools",
        "/Applications/Xcode.app/Contents/Developer",
    ],
    ids=["clt", "xcode"],
)
def test_relay_serve_passes_the_developer_git(
    rota: Call, child: type[Child], monkeypatch: pytest.MonkeyPatch, developer: str
) -> None:
    box = dataclasses.replace(RBOX, clt=Path(developer))
    monkeypatch.setattr(sandbox, "relay_sandbox", lambda **kwargs: box)
    assert rota("relay", "serve", unchecked=True)[0] == 0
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
        "--git",
        f"{developer}/usr/bin/git",
    ]
    assert child.instances[0].argv == sandbox.wrap_relay(
        inner, box, executable=SANDBOX_EXE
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
    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    code, data = rota("relay", "serve", unchecked=True)
    assert_error((code, data), 70, "internal")
    assert "중계기를 실행하지 못했습니다" in str(data["message"])
    after = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
    assert after == before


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
