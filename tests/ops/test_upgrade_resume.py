"""rota upgrade: automatic resume of stale idle main sessions, and the #689 fixes.

tmux, ps and the installed rota are fakes; git runs for real with frozen dates.
"""
# ruff: noqa: F811 - fixtures imported from test_upgrade are used as parameters

import json
import os
import sqlite3
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rota import store, upgrade
from rota.models import Grade, Lane, Task, TaskState
from rota.terminal import PaneRecord, record_path, save_record
from rota.upgrade import (
    IDLE_NOTES,
    OPEN_TIMEOUT_SEC,
    PS,
    RESUME_CONFIRM,
    RESUME_IDLE,
    RESUME_IDLE_BUNDLE,
    RULE_PATHS,
    TMUX_TIMEOUT_SEC,
    UpgradeEnv,
    UpgradeOutcome,
    check_stuck,
    parse_etime,
    resume_due,
    resume_sessions,
    rules_changed_at,
    run_resume_only,
    run_upgrade,
)
from test_upgrade import (  # noqa: F401
    NOW,
    OLD,
    ROTA,
    UV,
    Call,
    Repos,
    World,
    conn,
    git,
    isolated_git,
    repos,
    rota_home,
    world,
)

TMUX = Path("/", "opt", "fake", "tmux")
STARTED = NOW - timedelta(hours=1)
FORMAT = "#{session_name} #{pane_pid} #{pane_dead}"


def test_the_resume_constants_match_the_design() -> None:
    assert RESUME_IDLE == timedelta(minutes=10)
    assert TMUX_TIMEOUT_SEC == 10
    assert OPEN_TIMEOUT_SEC == 120
    assert PS == "/bin/ps"
    assert RULE_PATHS == ("CLAUDE.md", "AGENTS.md", ".claude/", "config/")


# parse_etime


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("12:31:49", timedelta(hours=12, minutes=31, seconds=49)),
        ("10-14:09:04", timedelta(days=10, hours=14, minutes=9, seconds=4)),
        ("05:07", timedelta(minutes=5, seconds=7)),
        ("   01:02:03\n", timedelta(hours=1, minutes=2, seconds=3)),
        ("00:00", timedelta(0)),
        ("1-00:00:00", timedelta(days=1)),
    ],
)
def test_parse_etime_reads_the_measured_forms(text: str, value: timedelta) -> None:
    assert parse_etime(text) == value


@pytest.mark.parametrize(
    "text",
    ["", "5", "1:2:3:4", "61:00", "00:60", "24:00:00", "a-01:00:00", "-1:00", "1-2:3"],
)
def test_parse_etime_refuses_other_text(text: str) -> None:
    with pytest.raises(ValueError):
        parse_etime(text)


# rules_changed_at


def dated_commit(
    repos: Repos, monkeypatch: pytest.MonkeyPatch, path: str, when: str
) -> None:
    monkeypatch.setenv("GIT_AUTHOR_DATE", when)
    monkeypatch.setenv("GIT_COMMITTER_DATE", when)
    target = repos.work / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(when, encoding="utf-8")
    git(repos.work, "add", ".")
    git(repos.work, "commit", "-qm", path)
    git(repos.work, "push", "-q", "origin", "main")
    git(repos.hub, "fetch", "-q", "origin")


@pytest.mark.parametrize(
    "path", ["CLAUDE.md", "AGENTS.md", ".claude/x.json", "config/main.md"]
)
def test_rules_changed_at_is_the_last_rule_commit_on_main(
    repos: Repos, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    dated_commit(repos, monkeypatch, path, "2026-11-20T10:00:00+00:00")
    dated_commit(repos, monkeypatch, "src/rota/x.py", "2026-11-25T10:00:00+00:00")
    assert rules_changed_at(repos.hub) == datetime.fromisoformat(
        "2026-11-20T10:00:00+00:00"
    )


def test_rules_changed_at_reads_origin_main_not_the_local_branch(
    repos: Repos, monkeypatch: pytest.MonkeyPatch
) -> None:
    dated_commit(repos, monkeypatch, "config/main.md", "2026-11-20T10:00:00+00:00")
    (repos.hub / "CLAUDE.md").write_text("local\n", encoding="utf-8")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-11-28T00:00:00+00:00")
    git(repos.hub, "add", ".")
    git(repos.hub, "commit", "-qm", "local")
    assert rules_changed_at(repos.hub) == datetime.fromisoformat(
        "2026-11-20T10:00:00+00:00"
    )


def test_no_rule_commit_is_none(repos: Repos) -> None:
    assert rules_changed_at(repos.hub) is None


def test_a_directory_that_is_not_a_repository_is_none(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    assert rules_changed_at(tmp_path / "plain") is None


# Fake tmux, ps and rota open


@dataclass
class Session:
    pane: str
    pid: str = "4242"
    dead: str = "0"
    session: str = ""
    etime: str = "01:00:00"
    display_code: int = 0
    ps_code: int = 0
    open_code: int = 0
    open_error: BaseException | None = None


@dataclass
class SessionRunner:
    """Answers tmux, ps and rota open; hands every other call to the upgrade fake."""

    inner: object
    sessions: dict[str, Session] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)

    def __call__(
        self, args: Sequence[str], *, timeout: float, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        args = list(args)
        if args[0] == str(TMUX):
            self.calls.append(Call(args, timeout, input))
            for name, item in self.sessions.items():
                if args == [
                    str(TMUX),
                    "display-message",
                    "-p",
                    "-t",
                    item.pane,
                    FORMAT,
                ]:
                    session = item.session or f"rota-{name}"
                    out = f"{session} {item.pid} {item.dead}\n"
                    return subprocess.CompletedProcess(args, item.display_code, out, "")
            return subprocess.CompletedProcess(args, 1, "", "can't find pane")
        if args[0] == PS:
            self.calls.append(Call(args, timeout, input))
            for item in self.sessions.values():
                if args == [PS, "-o", "etime=", "-p", item.pid]:
                    return subprocess.CompletedProcess(
                        args, item.ps_code, f"   {item.etime}\n", ""
                    )
            return subprocess.CompletedProcess(args, 1, "", "")
        if args[0] == str(ROTA) and args[1:2] == ["open"]:
            self.calls.append(Call(args, timeout, input))
            item = self.sessions[args[2]]
            if item.open_error is not None:
                raise item.open_error
            return subprocess.CompletedProcess(args, item.open_code, "{}\n", "")
        return self.inner(args, timeout=timeout, input=input)  # type: ignore[operator]

    def opens(self) -> list[list[str]]:
        return [call.args for call in self.calls if call.args[1:2] == ["open"]]


def add_task(
    conn: sqlite3.Connection, task_id: str, state: TaskState, target: str
) -> None:
    store.insert_task(
        conn,
        Task(
            id=task_id,
            target=target,
            title="T",
            grade=Grade.L2,
            lane=Lane.B,
            model="m",
            state=state,
            timeout_sec=60,
            created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00",
        ),
    )


def wait(
    conn: sqlite3.Connection,
    target: str,
    *,
    kind: str = "wait_start",
    note: str = "idle_prompt",
    at: datetime = NOW - timedelta(minutes=15),
) -> None:
    store.record_wait(
        conn, kind=kind, target=target, session_id="s-1", note=note, at=at.isoformat()
    )


def write_handoff(rota_home: Path, target: str, at: datetime) -> Path:
    path = rota_home / target / "handoff.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# 인계\n", encoding="utf-8")
    os.utime(path, (at.timestamp(), at.timestamp()))
    return path


def make_due(world: World, runner: SessionRunner, target: str, pane: str) -> Session:
    """A stale session that finished its bundle and has waited idle for 15 minutes."""
    root = world.rota_home / target
    save_record(record_path(root), PaneRecord(f"rota-{target}", pane, ("%90",)))
    item = Session(pane=pane, pid=str(4000 + len(runner.sessions)))
    runner.sessions[target] = item
    write_handoff(world.rota_home, target, NOW - timedelta(minutes=30))
    wait(world.conn, target)
    return item


def record_install(world: World, at: datetime) -> None:
    body = {"installed_at": at.isoformat(), "tags": {}}
    world.record_path.write_text(json.dumps(body), encoding="utf-8")


@pytest.fixture
def runner(world: World) -> SessionRunner:
    return SessionRunner(inner=world.runner)


def session_env(world: World, runner: SessionRunner, *targets: str) -> UpgradeEnv:
    return replace(world.env(), run=runner, targets=targets, tmux=TMUX)


def due(
    world: World, runner: SessionRunner, target: str = "sample", **kwargs: object
) -> bool:
    values: dict[str, object] = {
        "installed_at": NOW - timedelta(minutes=50),
        "rules_at": None,
        "now": NOW,
    }
    values.update(kwargs)
    return resume_due(
        world.conn,
        session_env(world, runner, target),
        target,
        **values,  # type: ignore[arg-type]
    )


# resume_due


def test_a_stale_idle_session_with_a_newer_handoff_is_due(
    world: World, runner: SessionRunner
) -> None:
    item = make_due(world, runner, "sample", "%3")
    assert due(world, runner) is True
    assert runner.calls[:2] == [
        Call(
            [str(TMUX), "display-message", "-p", "-t", "%3", FORMAT],
            TMUX_TIMEOUT_SEC,
            None,
        ),
        Call([PS, "-o", "etime=", "-p", item.pid], TMUX_TIMEOUT_SEC, None),
    ]
    assert runner.opens() == []


def test_a_rule_change_alone_makes_a_session_stale(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    assert due(world, runner, installed_at=None, rules_at=NOW - timedelta(minutes=50))
    assert not due(
        world, runner, installed_at=None, rules_at=STARTED - timedelta(seconds=1)
    )


@pytest.mark.parametrize(
    "installed_at", [None, STARTED, STARTED - timedelta(minutes=5)]
)
def test_a_session_started_after_the_install_is_not_stale(
    world: World, runner: SessionRunner, installed_at: datetime | None
) -> None:
    make_due(world, runner, "sample", "%3")
    assert due(world, runner, installed_at=installed_at) is False


def test_without_tmux_or_rota_nothing_is_due(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    env = session_env(world, runner, "sample")
    for missing in ({"tmux": None}, {"rota": None}):
        assert (
            resume_due(
                world.conn,
                replace(env, **missing),
                "sample",
                installed_at=NOW - timedelta(minutes=50),
                rules_at=None,
                now=NOW,
            )
            is False
        )
    assert runner.calls == []


def test_no_terminal_record_is_not_due(world: World, runner: SessionRunner) -> None:
    make_due(world, runner, "sample", "%3")
    record_path(world.rota_home / "sample").unlink()
    assert due(world, runner) is False


def test_a_broken_terminal_record_is_not_due(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    record_path(world.rota_home / "sample").write_text("{", encoding="utf-8")
    assert due(world, runner) is False


def test_a_record_of_another_session_is_not_due(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    save_record(record_path(world.rota_home / "sample"), PaneRecord("rota-other", "%3"))
    assert due(world, runner) is False


@pytest.mark.parametrize(
    "change",
    [
        {"display_code": 1},
        {"dead": "1"},
        {"session": "rota-other"},
        {"pid": "x"},
        {"ps_code": 1},
        {"etime": "garbage"},
    ],
)
def test_a_pane_that_cannot_be_read_is_not_due(
    world: World, runner: SessionRunner, change: dict[str, object]
) -> None:
    item = make_due(world, runner, "sample", "%3")
    for key, value in change.items():
        setattr(item, key, value)
    assert due(world, runner) is False


def test_a_missing_handoff_is_not_due(world: World, runner: SessionRunner) -> None:
    make_due(world, runner, "sample", "%3")
    (world.rota_home / "sample" / "handoff.md").unlink()
    assert due(world, runner) is False


def test_a_handoff_older_than_the_session_is_not_due(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    write_handoff(world.rota_home, "sample", STARTED - timedelta(seconds=1))
    assert due(world, runner) is False


def test_a_handoff_directory_is_not_due(world: World, runner: SessionRunner) -> None:
    make_due(world, runner, "sample", "%3")
    path = world.rota_home / "sample" / "handoff.md"
    path.unlink()
    path.mkdir()
    assert due(world, runner) is False


def test_a_session_whose_last_wait_ended_is_not_due(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    wait(world.conn, "sample", kind="wait_end", note="user_prompt_submit")
    assert due(world, runner) is False


@pytest.mark.parametrize("note", ["permission_prompt", "permission_request"])
def test_a_permission_wait_is_not_due(
    world: World, runner: SessionRunner, note: str
) -> None:
    make_due(world, runner, "sample", "%3")
    wait(world.conn, "sample", kind="wait_end", note="user_prompt_submit")
    wait(world.conn, "sample", note=note)
    assert due(world, runner) is False


def test_the_wait_must_be_ten_minutes_old(world: World, runner: SessionRunner) -> None:
    make_due(world, runner, "sample", "%3")
    wait(world.conn, "sample", kind="wait_end", note="user_prompt_submit")
    wait(world.conn, "sample", at=NOW - RESUME_IDLE + timedelta(seconds=1))
    assert due(world, runner) is False
    wait(world.conn, "sample", kind="wait_end", note="user_prompt_submit")
    wait(world.conn, "sample", at=NOW - RESUME_IDLE)
    assert due(world, runner) is True


def test_no_wait_at_all_is_not_due(world: World, runner: SessionRunner) -> None:
    make_due(world, runner, "sample", "%3")
    world.conn.execute("DELETE FROM events")
    world.conn.commit()
    assert due(world, runner) is False


def test_waits_of_another_target_do_not_count(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    wait(world.conn, "other", kind="wait_end", note="user_prompt_submit")
    assert due(world, runner) is True


@pytest.mark.parametrize(
    "state",
    [TaskState.RESERVED, TaskState.RUNNING, TaskState.GATING, TaskState.REVIEWING],
)
def test_an_active_task_of_the_target_blocks_the_resume(
    world: World, runner: SessionRunner, state: TaskState
) -> None:
    make_due(world, runner, "sample", "%3")
    add_task(world.conn, "m-a", state, "sample")
    assert due(world, runner) is False


def test_an_active_task_of_another_target_does_not_block(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    add_task(world.conn, "m-a", TaskState.RUNNING, "other")
    add_task(world.conn, "m-b", TaskState.PR_OPEN, "sample")
    assert due(world, runner) is True


def test_resume_due_never_raises(world: World, runner: SessionRunner) -> None:
    item = make_due(world, runner, "sample", "%3")
    item.display_code = 0

    def broken(
        args: Sequence[str], *, timeout: float, input: str | None = None
    ) -> None:
        raise subprocess.TimeoutExpired(list(args), timeout)

    env = replace(session_env(world, runner, "sample"), run=broken)
    assert (
        resume_due(world.conn, env, "sample", installed_at=NOW, rules_at=None, now=NOW)
        is False
    )


# resume_sessions


def test_resume_sessions_opens_every_due_target_in_name_order(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "zeta", "%5")
    make_due(world, runner, "alpha", "%3")
    record_install(world, NOW - timedelta(minutes=50))
    env = session_env(world, runner, "zeta", "alpha", "idle")
    resumed = resume_sessions(world.conn, env, installed_at=NOW - timedelta(minutes=50))
    assert resumed == (("alpha", "zeta"), ())
    assert runner.opens() == [
        [str(ROTA), "open", "alpha", "--resume", "--no-attach"],
        [str(ROTA), "open", "zeta", "--resume", "--no-attach"],
    ]
    assert {call.timeout for call in runner.calls if call.args[1:2] == ["open"]} == {
        OPEN_TIMEOUT_SEC
    }


def test_a_refused_or_failed_open_is_left_out(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "alpha", "%3").open_code = 64
    make_due(world, runner, "beta", "%4").open_error = subprocess.TimeoutExpired(
        ["rota"], OPEN_TIMEOUT_SEC
    )
    make_due(world, runner, "gamma", "%5")
    env = session_env(world, runner, "alpha", "beta", "gamma")
    assert resume_sessions(
        world.conn, env, installed_at=NOW - timedelta(minutes=50)
    ) == (("gamma",), ("alpha", "beta"))
    assert len(runner.opens()) == 3


def test_resume_sessions_reports_stale_sessions_it_left(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "busy", "%3")
    add_task(world.conn, "m-a", TaskState.RUNNING, "busy")
    make_due(world, runner, "typing", "%4")
    wait(world.conn, "typing", kind="wait_end", note="user_prompt_submit")
    make_due(world, runner, "nohandoff", "%5")
    (world.rota_home / "nohandoff" / "handoff.md").unlink()
    make_due(world, runner, "fresh", "%6").etime = "05:00"
    make_due(world, runner, "gone", "%7").display_code = 1
    env = session_env(world, runner, "busy", "typing", "nohandoff", "fresh", "gone")
    assert resume_sessions(
        world.conn, env, installed_at=NOW - timedelta(minutes=50)
    ) == ((), ("busy", "nohandoff", "typing"))
    assert runner.opens() == []


def test_resume_sessions_uses_the_rule_change_time(
    world: World, runner: SessionRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_due(world, runner, "sample", "%3")
    calls: list[Path] = []

    def changed(hub: Path) -> datetime:
        calls.append(hub)
        return NOW - timedelta(minutes=50)

    monkeypatch.setattr(upgrade, "rules_changed_at", changed)
    env = session_env(world, runner, "sample")
    assert resume_sessions(world.conn, env, installed_at=None) == (("sample",), ())
    assert calls == [world.repos.hub]


# run_upgrade


def run_with(
    world: World, runner: SessionRunner, *targets: str, **kwargs: object
) -> upgrade.UpgradeReport:
    values: dict[str, object] = {
        "auto": True,
        "enabled": True,
        "tag": None,
        "dry_run": False,
    }
    values.update(kwargs)
    return run_upgrade(world.conn, session_env(world, runner, *targets), **values)  # type: ignore[arg-type]


def test_an_install_resumes_the_stale_idle_session(
    world: World, runner: SessionRunner
) -> None:
    world.repos.release_tag("v0.27.0")
    make_due(world, runner, "sample", "%3")
    report = run_with(world, runner, "sample")
    assert report.outcome is UpgradeOutcome.INSTALLED
    assert report.resumed == ("sample",)
    assert report.stale == ()
    assert world.notes == []
    assert world.record()["last"]["resumed"] == ["sample"]
    assert runner.opens() == [[str(ROTA), "open", "sample", "--resume", "--no-attach"]]


def test_a_run_without_a_new_tag_uses_the_recorded_install_time(
    world: World, runner: SessionRunner
) -> None:
    record_install(world, NOW - timedelta(minutes=50))
    make_due(world, runner, "sample", "%3")
    report = run_with(world, runner, "sample")
    assert report.outcome is UpgradeOutcome.NONE
    assert report.resumed == ("sample",)


def test_a_session_started_after_the_recorded_install_is_left_alone(
    world: World, runner: SessionRunner
) -> None:
    record_install(world, STARTED - timedelta(minutes=1))
    make_due(world, runner, "sample", "%3")
    report = run_with(world, runner, "sample")
    assert report.resumed == ()
    assert runner.opens() == []


def test_a_busy_run_still_resumes(world: World, runner: SessionRunner) -> None:
    world.repos.release_tag("v0.27.0")
    record_install(world, NOW - timedelta(minutes=50))
    make_due(world, runner, "sample", "%3")
    add_task(world.conn, "m-a", TaskState.RUNNING, "other")
    report = run_with(world, runner, "sample")
    assert (report.outcome, report.reason) == (UpgradeOutcome.BUSY, "tasks")
    assert report.resumed == ("sample",)


@pytest.mark.parametrize("case", ["dry_run", "refused", "rolled_back"])
def test_no_resume_outside_none_busy_and_installed(
    world: World, runner: SessionRunner, case: str
) -> None:
    world.repos.release_tag("v0.27.0")
    record_install(world, NOW - timedelta(minutes=50))
    make_due(world, runner, "sample", "%3")
    kwargs: dict[str, object] = {}
    if case == "dry_run":
        kwargs["dry_run"] = True
    elif case == "refused":
        world.releases.answers["v0.27.0"] = None
    else:
        world.runner.broken["0.27.0"] = "guard_open"
    report = run_with(world, runner, "sample", **kwargs)
    assert report.resumed == ()
    assert [call for call in runner.calls if call.args[0] in (str(TMUX), PS)] == []
    assert runner.opens() == []


def test_a_held_lock_resumes_nothing(world: World, runner: SessionRunner) -> None:
    import fcntl

    make_due(world, runner, "sample", "%3")
    with (world.rota_home / "upgrade.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = run_with(world, runner, "sample")
    assert report.reason == "locked"
    assert runner.calls == []


def test_an_install_notifies_each_stale_session_it_left(
    world: World, runner: SessionRunner
) -> None:
    world.repos.release_tag("v0.27.0")
    make_due(world, runner, "beta", "%4")
    wait(world.conn, "beta", kind="wait_end", note="user_prompt_submit")
    make_due(world, runner, "alpha", "%3")
    wait(world.conn, "alpha", kind="wait_end", note="user_prompt_submit")
    wait(world.conn, "alpha", note="permission_prompt")
    make_due(world, runner, "gamma", "%5")
    report = run_with(world, runner, "alpha", "beta", "gamma", "none")
    assert report.outcome is UpgradeOutcome.INSTALLED
    assert (report.resumed, report.stale) == (("gamma",), ("alpha", "beta"))
    assert world.notes == [
        ("upgrade_done", "v0.27.0", "alpha"),
        ("upgrade_done", "v0.27.0", "beta"),
    ]
    assert world.record()["last"]["stale"] == ["alpha", "beta"]


@pytest.mark.parametrize("case", ["none", "busy"])
def test_stale_sessions_are_only_notified_after_an_install(
    world: World, runner: SessionRunner, case: str
) -> None:
    record_install(world, NOW - timedelta(minutes=50))
    if case == "busy":
        world.repos.release_tag("v0.27.0")
        add_task(world.conn, "m-a", TaskState.RUNNING, "other")
    make_due(world, runner, "sample", "%3")
    wait(world.conn, "sample", kind="wait_end", note="user_prompt_submit")
    report = run_with(world, runner, "sample")
    assert report.outcome is (
        UpgradeOutcome.BUSY if case == "busy" else UpgradeOutcome.NONE
    )
    assert report.stale == ("sample",)
    assert world.notes == []


# Fixes from the #689 review


def test_a_dry_run_sends_no_notification(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.releases.answers["v0.27.0"] = None
    report = world.run(dry_run=True)
    assert report.outcome is UpgradeOutcome.REFUSED
    assert world.notes == []
    assert not world.record_path.exists()


def test_a_dry_run_after_a_moved_tag_sends_no_notification(world: World) -> None:
    world.repos.move_tag(f"v{OLD}")
    world.repos.release_tag("v0.27.0")
    report = world.run(dry_run=True)
    assert report.reason == "tag_mismatch"
    assert world.notes == []


def test_a_failing_notification_does_not_stop_the_run(
    world: World, runner: SessionRunner
) -> None:
    world.repos.release_tag("v0.27.0")
    make_due(world, runner, "alpha", "%3")
    make_due(world, runner, "beta", "%4")
    for target in ("alpha", "beta"):
        wait(world.conn, target, kind="wait_end", note="user_prompt_submit")
    sent: list[str] = []

    def broken(event: str, tag: str, target: str) -> None:
        sent.append(target)
        raise OSError("ntfy down")

    env = replace(session_env(world, runner, "alpha", "beta"), notify=broken)
    report = run_upgrade(
        world.conn, env, auto=True, enabled=True, tag=None, dry_run=False
    )
    assert report.outcome is UpgradeOutcome.INSTALLED
    assert sent == ["alpha", "beta"]
    assert report.stale == ("alpha", "beta")
    assert world.record()["installed_at"] == NOW.isoformat()
    assert world.pauses() == []


@pytest.mark.parametrize(
    "error", [OSError("disk full"), sqlite3.OperationalError("locked")]
)
def test_a_failed_backup_installs_nothing_and_lifts_the_pause(
    world: World, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    world.repos.release_tag("v0.27.0")

    def broken(*args: object, **kwargs: object) -> Path:
        raise error

    monkeypatch.setattr(upgrade, "backup_state", broken)
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.FAILED, "backup_failed")
    assert world.runner.uv_calls() == []
    assert world.pauses() == []
    assert world.notes == [("upgrade_failed", "v0.27.0")]
    assert world.record()["last"]["reason"] == "backup_failed"
    assert world.record()["installed_at"] is None


@pytest.mark.parametrize("version", ["0.27.0.dev1", "0.27", "", "v0.26.5"])
def test_an_installed_version_that_is_not_x_y_z_fails_early(
    world: World, version: str
) -> None:
    world.repos.release_tag("v0.27.0")
    env = replace(world.env(), installed_version=version)
    report = run_upgrade(
        world.conn, env, auto=True, enabled=True, tag=None, dry_run=False
    )
    assert (report.outcome, report.reason) == (UpgradeOutcome.FAILED, "bad_version")
    assert not (world.rota_home / "upgrade.lock").exists()
    assert not world.record_path.exists()
    assert world.pauses() == []
    disabled = run_upgrade(
        world.conn, env, auto=True, enabled=False, tag=None, dry_run=False
    )
    assert disabled.outcome is UpgradeOutcome.DISABLED
    env = replace(env, uv=None)
    assert (
        run_upgrade(
            world.conn, env, auto=False, enabled=True, tag=None, dry_run=False
        ).reason
        == "bad_version"
    )


# Resume confirmation (ADR 0034)


def main_events(conn: sqlite3.Connection, kind: str) -> list[tuple[object, ...]]:
    return conn.execute(
        "SELECT id, target, actor, note, at FROM events WHERE kind = ? ORDER BY id",
        (kind,),
    ).fetchall()


def spawned(conn: sqlite3.Connection, target: str, at: datetime) -> int:
    return store.record_main_event(
        conn, kind="resume_spawned", target=target, actor="upgrade", at=at.isoformat()
    )


def test_the_confirm_constant_matches_the_design() -> None:
    assert RESUME_CONFIRM == timedelta(minutes=5)


def test_an_open_that_succeeded_records_resume_spawned(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "alpha", "%3")
    make_due(world, runner, "beta", "%4").open_code = 64
    before = store.max_event_id(world.conn)
    env = session_env(world, runner, "alpha", "beta")
    resume_sessions(world.conn, env, installed_at=NOW - timedelta(minutes=50))
    assert [row[1:] for row in main_events(world.conn, "resume_spawned")] == [
        ("alpha", "upgrade", str(before), NOW.isoformat())
    ]


def test_a_failed_spawn_record_keeps_the_target_resumed(
    world: World, runner: SessionRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_due(world, runner, "alpha", "%3")

    def broken(*args: object, **kwargs: object) -> int:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(store, "record_main_event", broken)
    env = session_env(world, runner, "alpha")
    assert resume_sessions(
        world.conn, env, installed_at=NOW - timedelta(minutes=50)
    ) == (("alpha",), ())


def test_a_spawn_without_a_session_start_after_five_minutes_is_stuck(
    world: World, runner: SessionRunner
) -> None:
    first = spawned(world.conn, "alpha", NOW - timedelta(minutes=5))
    env = session_env(world, runner, "alpha")
    assert check_stuck(world.conn, env) == ("alpha",)
    assert [row[1:] for row in main_events(world.conn, "resume_stuck")] == [
        ("alpha", "upgrade", str(first), NOW.isoformat())
    ]
    assert world.notes == [("resume_stuck", "", "alpha")]


def test_a_stuck_spawn_is_reported_once(world: World, runner: SessionRunner) -> None:
    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    env = session_env(world, runner, "alpha")
    assert check_stuck(world.conn, env) == ("alpha",)
    assert check_stuck(world.conn, env) == ()
    assert len(main_events(world.conn, "resume_stuck")) == 1
    assert world.notes == [("resume_stuck", "", "alpha")]


def test_a_young_spawn_is_not_stuck_yet(world: World, runner: SessionRunner) -> None:
    spawned(world.conn, "alpha", NOW - timedelta(minutes=4, seconds=59))
    assert check_stuck(world.conn, session_env(world, runner, "alpha")) == ()
    assert main_events(world.conn, "resume_stuck") == []
    assert world.notes == []


def test_a_session_start_after_the_spawn_confirms_it(
    world: World, runner: SessionRunner
) -> None:
    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    store.record_main_event(
        world.conn,
        kind="session_start",
        target="alpha",
        actor="hook",
        at=(NOW - timedelta(minutes=29)).isoformat(),
    )
    assert check_stuck(world.conn, session_env(world, runner, "alpha")) == ()
    assert world.notes == []


def test_only_the_last_spawn_counts(world: World, runner: SessionRunner) -> None:
    spawned(world.conn, "alpha", NOW - timedelta(minutes=60))
    store.record_main_event(
        world.conn,
        kind="session_start",
        target="alpha",
        actor="hook",
        at=(NOW - timedelta(minutes=59)).isoformat(),
    )
    last = spawned(world.conn, "alpha", NOW - timedelta(minutes=10))
    assert check_stuck(world.conn, session_env(world, runner, "alpha")) == ("alpha",)
    assert main_events(world.conn, "resume_stuck")[0][3] == str(last)


def test_a_session_start_of_another_target_does_not_confirm(
    world: World, runner: SessionRunner
) -> None:
    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    store.record_main_event(
        world.conn,
        kind="session_start",
        target="beta",
        actor="hook",
        at=NOW.isoformat(),
    )
    spawned(world.conn, "beta", NOW - timedelta(minutes=30))
    env = session_env(world, runner, "beta", "alpha", "gamma")
    assert check_stuck(world.conn, env) == ("alpha", "beta")
    assert world.notes == [
        ("resume_stuck", "", "alpha"),
        ("resume_stuck", "", "beta"),
    ]


def test_a_target_outside_the_list_is_not_checked(
    world: World, runner: SessionRunner
) -> None:
    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    assert check_stuck(world.conn, session_env(world, runner, "beta")) == ()


@pytest.mark.parametrize("at", ["not a time", "2026-11-30T00:00:00"])
def test_a_spawn_with_an_unreadable_time_is_skipped(
    world: World, runner: SessionRunner, at: str
) -> None:
    store.record_main_event(
        world.conn, kind="resume_spawned", target="alpha", actor="upgrade", at=at
    )
    spawned(world.conn, "beta", NOW - timedelta(minutes=30))
    env = session_env(world, runner, "alpha", "beta")
    assert check_stuck(world.conn, env) == ("beta",)


def test_a_failing_notification_still_records_stuck(
    world: World, runner: SessionRunner
) -> None:
    def broken(event: str, tag: str, target: str) -> None:
        raise RuntimeError("ntfy down")

    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    env = replace(session_env(world, runner, "alpha"), notify=broken)
    assert check_stuck(world.conn, env) == ("alpha",)
    assert len(main_events(world.conn, "resume_stuck")) == 1


def test_a_run_reports_stuck_sessions_and_records_them(
    world: World, runner: SessionRunner
) -> None:
    record_install(world, NOW - timedelta(minutes=50))
    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    report = run_with(world, runner, "alpha")
    assert report.outcome is UpgradeOutcome.NONE
    assert report.stuck == ("alpha",)
    assert world.record()["last"]["stuck"] == ["alpha"]
    assert world.notes == [("resume_stuck", "", "alpha")]


def test_a_run_checks_stuck_before_it_resumes(
    world: World, runner: SessionRunner
) -> None:
    record_install(world, NOW - timedelta(minutes=50))
    make_due(world, runner, "sample", "%3")
    report = run_with(world, runner, "sample")
    assert report.resumed == ("sample",)
    assert report.stuck == ()
    assert [row[1] for row in main_events(world.conn, "resume_spawned")] == ["sample"]
    assert world.notes == []


def test_a_failing_stuck_check_does_not_stop_the_run(
    world: World, runner: SessionRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(conn: sqlite3.Connection, env: UpgradeEnv) -> tuple[str, ...]:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(upgrade, "check_stuck", broken)
    record_install(world, NOW - timedelta(minutes=50))
    make_due(world, runner, "sample", "%3")
    report = run_with(world, runner, "sample")
    assert report.stuck == ()
    assert report.resumed == ("sample",)


def test_a_held_lock_checks_nothing(world: World, runner: SessionRunner) -> None:
    import fcntl

    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    with (world.rota_home / "upgrade.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = run_with(world, runner, "alpha")
    assert report.stuck == ()
    assert main_events(world.conn, "resume_stuck") == []


# Bundle end signal (ADR 0034)


def bundle_end(conn: sqlite3.Connection, target: str, at: datetime | str) -> int:
    value = at if isinstance(at, str) else at.isoformat()
    return store.record_main_event(
        conn, kind="bundle_end", target=target, actor="main", at=value
    )


def make_bundle_due(
    world: World, runner: SessionRunner, target: str, pane: str
) -> Session:
    """A fresh session whose bundle ended and which has waited idle for a minute."""
    item = make_due(world, runner, target, pane)
    bundle_end(world.conn, target, NOW - timedelta(minutes=20))
    world.conn.execute("DELETE FROM events WHERE kind = 'wait_start'")
    wait(world.conn, target, at=NOW - timedelta(minutes=1))
    return item


def fresh(world: World, runner: SessionRunner, target: str = "sample") -> bool:
    """resume_due for a session that is not stale: no install, no rule change."""
    return due(world, runner, target, installed_at=None, rules_at=None)


def test_the_bundle_idle_constant_matches_the_design() -> None:
    assert RESUME_IDLE_BUNDLE == timedelta(minutes=1)


def test_a_bundle_end_after_the_start_makes_a_fresh_session_due(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    assert fresh(world, runner) is True


def test_a_fresh_session_without_a_bundle_end_is_not_due(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    assert fresh(world, runner) is False


def test_a_bundle_end_before_the_start_does_not_count(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    world.conn.execute("DELETE FROM events WHERE kind = 'bundle_end'")
    bundle_end(world.conn, "sample", STARTED - timedelta(seconds=1))
    assert fresh(world, runner) is False


def test_a_bundle_end_of_another_target_does_not_count(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    world.conn.execute("DELETE FROM events WHERE kind = 'bundle_end'")
    bundle_end(world.conn, "other", NOW - timedelta(minutes=20))
    assert fresh(world, runner) is False


@pytest.mark.parametrize("at", ["not a time", "2026-11-30T02:50:00"])
def test_a_bundle_end_with_an_unreadable_time_does_not_count(
    world: World, runner: SessionRunner, at: str
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    world.conn.execute("DELETE FROM events WHERE kind = 'bundle_end'")
    bundle_end(world.conn, "sample", at)
    assert fresh(world, runner) is False


def test_an_unreadable_bundle_end_does_not_hide_a_valid_one(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    bundle_end(world.conn, "sample", "not a time")
    assert fresh(world, runner) is True


def test_a_bundle_end_waits_one_minute_of_idle(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    world.conn.execute("DELETE FROM events WHERE kind = 'wait_start'")
    wait(world.conn, "sample", at=NOW - timedelta(seconds=59))
    assert fresh(world, runner) is False


def test_a_stale_session_with_a_bundle_end_also_waits_one_minute(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    assert due(world, runner) is True


def test_a_stale_session_without_a_bundle_end_still_waits_ten_minutes(
    world: World, runner: SessionRunner
) -> None:
    make_due(world, runner, "sample", "%3")
    world.conn.execute("DELETE FROM events WHERE kind = 'wait_start'")
    wait(world.conn, "sample", at=NOW - timedelta(minutes=9))
    assert due(world, runner) is False


def test_a_bundle_end_still_needs_a_newer_handoff(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    write_handoff(world.rota_home, "sample", STARTED - timedelta(minutes=1))
    assert fresh(world, runner) is False


def test_a_bundle_end_still_needs_an_idle_prompt(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    wait(world.conn, "sample", kind="wait_end", note="user_prompt_submit")
    assert fresh(world, runner) is False


def test_a_bundle_end_still_waits_for_active_tasks(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    add_task(world.conn, "m-a", TaskState.RUNNING, "sample")
    assert fresh(world, runner) is False


def test_resume_sessions_resumes_a_fresh_session_after_its_bundle_end(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    env = session_env(world, runner, "sample")
    assert resume_sessions(world.conn, env, installed_at=None) == (("sample",), ())
    assert runner.opens() == [[str(ROTA), "open", "sample", "--resume", "--no-attach"]]
    assert [row[1] for row in main_events(world.conn, "resume_spawned")] == ["sample"]


def test_a_fresh_session_that_is_not_due_yet_is_not_reported_stale(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    world.conn.execute("DELETE FROM events WHERE kind = 'wait_start'")
    wait(world.conn, "sample", at=NOW - timedelta(seconds=30))
    env = session_env(world, runner, "sample")
    assert resume_sessions(world.conn, env, installed_at=None) == ((), ())
    assert runner.opens() == []


def test_a_run_upgrade_also_resumes_after_a_bundle_end(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    report = run_with(world, runner, "sample")
    assert report.outcome is UpgradeOutcome.NONE
    assert report.resumed == ("sample",)


# run_resume_only


def resume_only(
    world: World, runner: SessionRunner, *targets: str, **kwargs: object
) -> upgrade.UpgradeReport:
    env = replace(session_env(world, runner, *targets), **kwargs)  # type: ignore[arg-type]
    return run_resume_only(world.conn, env, enabled=True)


def test_resume_only_resumes_after_a_bundle_end_without_uv(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    report = resume_only(world, runner, "sample", uv=None)
    assert report == upgrade.UpgradeReport(
        outcome=UpgradeOutcome.NONE,
        previous=OLD,
        started_at=NOW.isoformat(),
        resumed=("sample",),
    )
    assert runner.opens() == [[str(ROTA), "open", "sample", "--resume", "--no-attach"]]


def test_resume_only_reads_the_install_time_from_the_record(
    world: World, runner: SessionRunner
) -> None:
    record_install(world, NOW - timedelta(minutes=50))
    make_due(world, runner, "sample", "%3")
    assert resume_only(world, runner, "sample").resumed == ("sample",)


@pytest.mark.parametrize("value", ["not a time", "2026-11-30T02:10:00", None])
def test_resume_only_ignores_an_unreadable_install_time(
    world: World, runner: SessionRunner, value: str | None
) -> None:
    body = {"installed_at": value, "tags": {}}
    world.record_path.write_text(json.dumps(body), encoding="utf-8")
    make_due(world, runner, "sample", "%3")
    report = resume_only(world, runner, "sample")
    assert report.outcome is UpgradeOutcome.NONE
    assert report.resumed == ()
    assert runner.opens() == []


def test_resume_only_reports_stale_sessions_it_left(
    world: World, runner: SessionRunner
) -> None:
    record_install(world, NOW - timedelta(minutes=50))
    make_due(world, runner, "sample", "%3")
    wait(world.conn, "sample", kind="wait_end", note="user_prompt_submit")
    report = resume_only(world, runner, "sample")
    assert (report.resumed, report.stale) == ((), ("sample",))
    assert world.notes == []


def test_resume_only_reports_stuck_sessions(
    world: World, runner: SessionRunner
) -> None:
    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    report = resume_only(world, runner, "alpha")
    assert report.stuck == ("alpha",)
    assert world.notes == [("resume_stuck", "", "alpha")]


def test_resume_only_checks_stuck_before_it_resumes(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    report = resume_only(world, runner, "sample")
    assert (report.resumed, report.stuck) == (("sample",), ())
    assert world.notes == []


def test_a_failing_stuck_check_does_not_stop_resume_only(
    world: World, runner: SessionRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(conn: sqlite3.Connection, env: UpgradeEnv) -> tuple[str, ...]:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(upgrade, "check_stuck", broken)
    make_bundle_due(world, runner, "sample", "%3")
    report = resume_only(world, runner, "sample")
    assert (report.stuck, report.resumed) == ((), ("sample",))


def test_resume_only_does_nothing_of_an_upgrade(
    world: World, runner: SessionRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    forwarded: list[Path] = []
    monkeypatch.setattr(
        upgrade, "_fast_forward", lambda hub: forwarded.append(hub) or True
    )
    world.repos.release_tag("v0.27.0")
    record_install(world, NOW - timedelta(minutes=50))
    before = world.record_path.read_bytes()
    make_bundle_due(world, runner, "sample", "%3")
    report = resume_only(world, runner, "sample")
    assert report.outcome is UpgradeOutcome.NONE
    assert report.tag is None
    assert world.runner.calls == []
    assert world.releases.calls == []
    assert forwarded == []
    assert world.record_path.read_bytes() == before
    assert world.pauses() == []
    assert world.notes == []
    assert [call.args[:2] for call in runner.calls if call.args[0] == str(ROTA)] == [
        [str(ROTA), "open"]
    ]


def test_resume_only_writes_no_record(world: World, runner: SessionRunner) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    resume_only(world, runner, "sample")
    assert not world.record_path.exists()


def test_resume_only_when_disabled_does_nothing(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    env = session_env(world, runner, "sample", "alpha")
    report = run_resume_only(world.conn, env, enabled=False)
    assert report == upgrade.UpgradeReport(
        outcome=UpgradeOutcome.DISABLED, previous=OLD, started_at=NOW.isoformat()
    )
    assert runner.calls == []
    assert main_events(world.conn, "resume_stuck") == []


def test_resume_only_with_a_held_lock_is_busy(
    world: World, runner: SessionRunner
) -> None:
    import fcntl

    make_bundle_due(world, runner, "sample", "%3")
    spawned(world.conn, "alpha", NOW - timedelta(minutes=30))
    with (world.rota_home / "upgrade.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report = resume_only(world, runner, "sample", "alpha")
    assert (report.outcome, report.reason) == (UpgradeOutcome.BUSY, "locked")
    assert (report.resumed, report.stale, report.stuck) == ((), (), ())
    assert runner.calls == []
    assert main_events(world.conn, "resume_stuck") == []


def test_resume_only_releases_the_lock(world: World, runner: SessionRunner) -> None:
    import fcntl

    resume_only(world, runner, "sample")
    with (world.rota_home / "upgrade.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


# Codex main (m-resume-codex)


def codex_env(world: World, runner: SessionRunner, *targets: str) -> UpgradeEnv:
    return replace(session_env(world, runner, *targets), main_agent="codex")


def codex_due(world: World, runner: SessionRunner, target: str = "sample") -> bool:
    return resume_due(
        world.conn,
        codex_env(world, runner, target),
        target,
        installed_at=None,
        rules_at=None,
        now=NOW,
    )


def make_codex_bundle_due(
    world: World, runner: SessionRunner, target: str, pane: str, *, idle: timedelta
) -> Session:
    item = make_bundle_due(world, runner, target, pane)
    world.conn.execute("DELETE FROM events WHERE kind = 'wait_start'")
    wait(world.conn, target, note="idle_stop", at=NOW - idle)
    return item


def test_the_idle_notes_match_the_design() -> None:
    assert IDLE_NOTES == {"claude": "idle_prompt", "codex": "idle_stop"}


def test_the_upgrade_env_defaults_to_a_claude_main(world: World) -> None:
    assert world.env().main_agent == "claude"


def test_a_codex_main_resumes_one_minute_after_an_idle_stop(
    world: World, runner: SessionRunner
) -> None:
    make_codex_bundle_due(world, runner, "sample", "%3", idle=timedelta(minutes=1))
    assert codex_due(world, runner) is True


def test_a_codex_main_waits_the_whole_minute(
    world: World, runner: SessionRunner
) -> None:
    make_codex_bundle_due(world, runner, "sample", "%3", idle=timedelta(seconds=59))
    assert codex_due(world, runner) is False


def test_a_codex_main_does_not_resume_on_an_idle_prompt(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    assert codex_due(world, runner) is False


def test_a_claude_main_does_not_resume_on_an_idle_stop(
    world: World, runner: SessionRunner
) -> None:
    make_codex_bundle_due(world, runner, "sample", "%3", idle=timedelta(minutes=5))
    assert fresh(world, runner) is False


def test_a_codex_wait_that_ended_is_not_due(
    world: World, runner: SessionRunner
) -> None:
    make_codex_bundle_due(world, runner, "sample", "%3", idle=timedelta(minutes=5))
    wait(
        world.conn,
        "sample",
        kind="wait_end",
        note="user_prompt_submit",
        at=NOW - timedelta(minutes=4),
    )
    assert codex_due(world, runner) is False


def test_an_unknown_main_agent_never_resumes(
    world: World, runner: SessionRunner
) -> None:
    make_bundle_due(world, runner, "sample", "%3")
    env = replace(session_env(world, runner, "sample"), main_agent="other")
    assert (
        resume_due(world.conn, env, "sample", installed_at=None, rules_at=None, now=NOW)
        is False
    )


def test_resume_sessions_opens_a_due_codex_main(
    world: World, runner: SessionRunner
) -> None:
    make_codex_bundle_due(world, runner, "alpha", "%3", idle=timedelta(minutes=2))
    env = codex_env(world, runner, "alpha")
    assert resume_sessions(world.conn, env, installed_at=None) == (("alpha",), ())
    assert runner.opens() == [[str(ROTA), "open", "alpha", "--resume", "--no-attach"]]


def test_a_session_start_during_the_open_confirms_the_resume(
    world: World, runner: SessionRunner
) -> None:
    """Codex rota open returns after session_start, so it lands before the spawn."""
    make_codex_bundle_due(world, runner, "alpha", "%3", idle=timedelta(minutes=2))
    inner_open = runner.sessions["alpha"]
    original = runner.__call__

    def opening(
        args: Sequence[str], *, timeout: float, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        if list(args)[1:2] == ["open"]:
            store.record_main_event(
                world.conn,
                kind="session_start",
                target="alpha",
                actor="hook",
                at=NOW.isoformat(),
            )
        return original(args, timeout=timeout, input=input)

    assert inner_open.open_code == 0
    env = replace(codex_env(world, runner, "alpha"), run=opening)
    assert resume_sessions(world.conn, env, installed_at=None) == (("alpha",), ())
    later = replace(env, now=lambda: NOW + timedelta(minutes=30))
    assert check_stuck(world.conn, later) == ()
    assert main_events(world.conn, "resume_stuck") == []
    assert world.notes == []


def test_a_session_start_older_than_the_spawn_note_does_not_confirm(
    world: World, runner: SessionRunner
) -> None:
    store.record_main_event(
        world.conn,
        kind="session_start",
        target="alpha",
        actor="hook",
        at=(NOW - timedelta(minutes=40)).isoformat(),
    )
    before = store.max_event_id(world.conn)
    spawn = store.record_main_event(
        world.conn,
        kind="resume_spawned",
        target="alpha",
        actor="upgrade",
        at=(NOW - timedelta(minutes=30)).isoformat(),
        note=str(before),
    )
    assert check_stuck(world.conn, session_env(world, runner, "alpha")) == ("alpha",)
    assert main_events(world.conn, "resume_stuck")[0][3] == str(spawn)


def test_a_session_start_of_another_target_after_the_note_does_not_confirm(
    world: World, runner: SessionRunner
) -> None:
    before = store.max_event_id(world.conn)
    store.record_main_event(
        world.conn,
        kind="session_start",
        target="beta",
        actor="hook",
        at=(NOW - timedelta(minutes=31)).isoformat(),
    )
    store.record_main_event(
        world.conn,
        kind="resume_spawned",
        target="alpha",
        actor="upgrade",
        at=(NOW - timedelta(minutes=30)).isoformat(),
        note=str(before),
    )
    assert check_stuck(world.conn, session_env(world, runner, "alpha")) == ("alpha",)


@pytest.mark.parametrize("note", ["x", "-1", "1.5", ""])
def test_a_spawn_note_that_is_not_an_event_id_keeps_the_old_check(
    world: World, runner: SessionRunner, note: str
) -> None:
    store.record_main_event(
        world.conn,
        kind="session_start",
        target="alpha",
        actor="hook",
        at=(NOW - timedelta(minutes=40)).isoformat(),
    )
    store.record_main_event(
        world.conn,
        kind="resume_spawned",
        target="alpha",
        actor="upgrade",
        at=(NOW - timedelta(minutes=30)).isoformat(),
        note=note,
    )
    assert check_stuck(world.conn, session_env(world, runner, "alpha")) == ("alpha",)


def test_a_failed_event_id_read_records_a_spawn_without_a_note(
    world: World, runner: SessionRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_due(world, runner, "alpha", "%3")

    def broken(conn: sqlite3.Connection) -> int:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(store, "max_event_id", broken)
    env = session_env(world, runner, "alpha")
    assert resume_sessions(
        world.conn, env, installed_at=NOW - timedelta(minutes=50)
    ) == (("alpha",), ())
    assert [row[3] for row in main_events(world.conn, "resume_spawned")] == [None]
