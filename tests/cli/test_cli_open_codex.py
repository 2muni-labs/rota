"""rota open with [main] agent = "codex" (technical design 5.6, m-open-codex)."""
# ruff: noqa: F811 - fixtures imported from test_cli are used as parameters

import json
import os
import stat
import tomllib
from pathlib import Path

import pytest

from rota import launcher, selfcheck, selfcheck_codex, store
from rota.models import TaskState
from test_cli import (  # noqa: F401
    CLAUDE_BIN,
    CODEX_BIN,
    TARGET,
    USAGE,
    Call,
    Env,
    FakeTerminal,
    Recorder,
    assert_error,
    connect,
    env,
    insert,
    open_options,
    openable,
    pause_rows,
    repo,
    rota,
    target,
    terminals,
    write,
)

pytestmark = pytest.mark.usefixtures("openable")

CODEX_ONLY = f'[main]\nagent = "codex"\n[agents]\ncodex = "{CODEX_BIN}"\n'
BOTH = (
    f'[main]\nagent = "codex"\n[agents]\nclaude = "{CLAUDE_BIN}"\n'
    f'codex = "{CODEX_BIN}"\n'
)
MODEL = "gpt-test-sol"


@pytest.fixture(autouse=True)
def codex_main(env: Env, monkeypatch: pytest.MonkeyPatch, openable: None) -> Recorder:
    write(env.rota_home / "config", CODEX_ONLY)
    model = Recorder((MODEL, "record"))
    monkeypatch.setattr(selfcheck_codex, "recorded_model", model)
    return model


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder(True)
    monkeypatch.setattr(launcher, "wait_for_session_start", recorder)
    return recorder


def codex_home(env: Env) -> Path:
    return env.rota_home / "codex-main"


def codex_argv(repo: Path, *prompt: str) -> list[str]:
    return [
        CODEX_BIN,
        "-C",
        str(repo),
        "--profile",
        "main",
        "--dangerously-bypass-hook-trust",
        *(prompt or (launcher.CODEX_START_PROMPT,)),
    ]


def codex_env(env: Env) -> dict[str, str]:
    return {
        "ROTA_TARGET": TARGET,
        "ROTA_HUB": str(env.hub),
        "ROTA_HOME": str(env.rota_home),
        "CODEX_HOME": str(codex_home(env)),
    }


def test_open_launches_codex_with_its_home(
    rota: Call,
    env: Env,
    repo: Path,
    terminals: list[FakeTerminal],
    started: Recorder,
    codex_main: Recorder,
) -> None:
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data == {
        "ok": True,
        "target": TARGET,
        "session": f"rota-{TARGET}",
        "opened": True,
        "warnings": [],
        "attach": False,
        "respawned": False,
    }
    [terminal] = terminals
    assert terminal.calls[:2] == [
        ("has_session",),
        ("open", repo, codex_env(env), codex_argv(repo)),
    ]
    assert [call[0] for call in terminal.calls[2:]] == ["split", "split"]
    home = codex_home(env)
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    config_toml = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert config_toml["model"] == MODEL
    assert codex_main == [{"args": (env.hub, env.rota_home)}]
    assert os.readlink(home / "auth.json") == str(env.home / ".codex" / "auth.json")
    assert not (env.paths.root / "claude-settings.json").exists()
    assert len(started) == 1
    call = started[0]
    assert call["args"] == (env.rota_home / "state.db",)
    assert call["target"] == TARGET
    assert isinstance(call["after_id"], int)
    assert pause_rows(env) == []


def test_open_with_claude_also_configured_still_launches_codex(
    rota: Call, env: Env, repo: Path, terminals: list[FakeTerminal], started: Recorder
) -> None:
    write(env.rota_home / "config", BOTH)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert terminals[0].calls[1] == ("open", repo, codex_env(env), codex_argv(repo))


def test_the_session_start_wait_starts_after_the_last_event(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[int, int]] = []

    def check(db: Path, *, target: str, after_id: int, **kwargs: object) -> bool:
        conn = store.connect(db)
        try:
            seen.append((after_id, store.max_event_id(conn)))
        finally:
            conn.close()
        return True

    with connect(env) as conn:
        store.record_main_event(
            conn,
            kind="session_start",
            target=TARGET,
            actor="hook",
            at="2026-12-07T00:00:00+00:00",
        )
    monkeypatch.setattr(launcher, "wait_for_session_start", check)
    code, data = rota("open", TARGET)
    assert code == 0, data
    [(after_id, latest)] = seen
    assert after_id >= 1
    assert after_id == latest


def test_open_without_a_codex_path_is_refused(
    rota: Call, env: Env, terminals: list[FakeTerminal], started: Recorder
) -> None:
    write(
        env.rota_home / "config",
        f'[main]\nagent = "codex"\n[agents]\nclaude = "{CLAUDE_BIN}"\n',
    )
    assert_error(rota("open", TARGET, unchecked=True), USAGE, "refused")
    assert all(call[0] != "open" for terminal in terminals for call in terminal.calls)
    assert started == []


def test_open_needs_no_claude_and_does_not_pause_for_it(
    rota: Call, env: Env, terminals: list[FakeTerminal], started: Recorder
) -> None:
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert terminals[0].calls[1][3][0] == CODEX_BIN
    # Claude is not configured: its current check must not run at all.
    assert selfcheck.check_current_claude == []  # type: ignore[comparison-overlap]
    assert "agent_unverified" not in [reason for reason, _ in pause_rows(env)]


def test_instructions_too_large_open_nothing(
    rota: Call, env: Env, repo: Path, terminals: list[FakeTerminal], started: Recorder
) -> None:
    write(repo / "CLAUDE.md", "x" * (64 * 1024))
    assert_error(rota("open", TARGET, unchecked=True), USAGE, "instructions_too_large")
    assert all(call[0] != "open" for terminal in terminals for call in terminal.calls)
    assert not codex_home(env).exists()
    assert started == []


def test_an_unsafe_auth_json_opens_nothing(
    rota: Call, env: Env, terminals: list[FakeTerminal], started: Recorder
) -> None:
    home = codex_home(env)
    home.mkdir(parents=True)
    (home / "auth.json").write_text("copied")
    assert_error(rota("open", TARGET, unchecked=True), USAGE, "codex_home_unsafe")
    assert all(call[0] != "open" for terminal in terminals for call in terminal.calls)
    assert started == []


def test_a_missing_session_start_pauses_dispatch(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(launcher, "wait_for_session_start", Recorder(False))
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["opened"] is True
    assert data["warnings"][-1] == launcher.MAIN_HOOKS_WARNING
    assert pause_rows(env) == [(f"main_hooks_missing:{TARGET}", TARGET)]


def test_a_found_session_start_lifts_the_pause(
    rota: Call, env: Env, terminals: list[FakeTerminal], started: Recorder
) -> None:
    with connect(env) as conn:
        store.add_pause(
            conn,
            f"main_hooks_missing:{TARGET}",
            since="2026-12-07T00:00:00+00:00",
            note=TARGET,
        )
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert launcher.MAIN_HOOKS_WARNING not in data["warnings"]
    assert pause_rows(env) == []


def test_a_found_session_start_keeps_another_targets_pause(
    rota: Call, env: Env, terminals: list[FakeTerminal], started: Recorder
) -> None:
    since = "2026-12-07T00:00:00+00:00"
    with connect(env) as conn:
        store.add_pause(conn, "main_hooks_missing:other", since=since, note="other")
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert launcher.MAIN_HOOKS_WARNING not in data["warnings"]
    with connect(env) as conn:
        assert [(p.reason, p.note) for p in store.list_pauses(conn)] == [
            ("main_hooks_missing:other", "other")
        ]


def test_a_missing_session_start_keeps_another_targets_pause(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    since = "2026-12-07T00:00:00+00:00"
    with connect(env) as conn:
        store.add_pause(conn, "main_hooks_missing:other", since=since, note="other")
    monkeypatch.setattr(launcher, "wait_for_session_start", Recorder(False))
    code, data = rota("open", TARGET)
    assert code == 0, data
    with connect(env) as conn:
        assert sorted((p.reason, p.note) for p in store.list_pauses(conn)) == sorted(
            [
                ("main_hooks_missing:other", "other"),
                (f"main_hooks_missing:{TARGET}", TARGET),
            ]
        )


def test_attaching_to_an_existing_session_checks_the_codex_pane(
    rota: Call, env: Env, terminals: list[FakeTerminal], started: Recorder
) -> None:
    open_options(terminals)["exists"] = True
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert terminals[0].calls == [
        ("has_session",),
        ("main_pane_status", Path(CODEX_BIN)),
    ]
    assert not codex_home(env).exists()
    assert started == []


def test_resume_respawns_codex_with_the_handoff_prompt(
    rota: Call, env: Env, repo: Path, terminals: list[FakeTerminal], started: Recorder
) -> None:
    handoff = env.paths.root / "handoff.md"
    write(handoff, "# 인계\n")
    open_options(terminals)["exists"] = True
    code, data = rota("open", TARGET, "--resume", "--no-attach")
    assert code == 0, data
    assert data["respawned"] is True
    respawns = [call for call in terminals[0].calls if call[0] == "respawn"]
    assert respawns == [
        (
            "respawn",
            repo,
            codex_env(env),
            codex_argv(repo, launcher.RESUME_PROMPT.format(path=handoff)),
        )
    ]
    assert (codex_home(env) / "hooks.json").is_file()
    assert len(started) == 1


def test_resume_opens_a_new_codex_session_when_none_exists(
    rota: Call, env: Env, repo: Path, terminals: list[FakeTerminal], started: Recorder
) -> None:
    code, data = rota("open", TARGET, "--resume", "--no-attach")
    assert code == 0, data
    assert data["opened"] is True
    opens = [call for call in terminals[0].calls if call[0] == "open"]
    assert opens == [
        ("open", repo, codex_env(env), codex_argv(repo, launcher.MEMORY_PROMPT))
    ]


def test_resume_refuses_while_a_task_is_active(
    rota: Call, env: Env, terminals: list[FakeTerminal], started: Recorder
) -> None:
    insert(env, "m-busy", TaskState.RUNNING)
    open_options(terminals)["exists"] = True
    code, data = rota("open", TARGET, "--resume", unchecked=True)
    assert code == USAGE
    assert data["error"] == "busy"
    assert all(call[0] != "respawn" for call in terminals[0].calls)
    assert started == []


def test_a_claude_main_is_unchanged(
    rota: Call, env: Env, terminals: list[FakeTerminal], started: Recorder
) -> None:
    write(
        env.rota_home / "config",
        f'[agents]\nclaude = "{CLAUDE_BIN}"\ncodex = "{CODEX_BIN}"\n',
    )
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert terminals[0].calls[1][3][0] == CLAUDE_BIN
    assert not codex_home(env).exists()
    assert started == []
    assert json.loads((env.paths.root / "claude-settings.json").read_text())
