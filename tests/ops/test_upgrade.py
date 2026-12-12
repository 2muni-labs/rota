"""rota upgrade: install a released tag when idle, check it and roll back (ADR 0033).

git runs for real on local repositories with frozen commit dates. uv, the installed
rota and the GitHub release lookup are fakes; the real uv tool install never runs.
"""

import dataclasses
import fcntl
import json
import sqlite3
import stat
import subprocess
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rota import github, store, upgrade
from rota.github import Release
from rota.models import Grade, Lane, Task, TaskState
from rota.upgrade import (
    ACTIVE_STATES,
    BACKUP_KEEP,
    BUSY_RETRY,
    BUSY_TIMEOUT,
    CHECK_TIMEOUT_SEC,
    EXIT_CODES,
    INSTALL_TIMEOUT_SEC,
    PAUSE_REASON,
    RELEASE_AUTHOR,
    RESUME_BLOCKING_STATES,
    TAG_PATTERN,
    UpgradeEnv,
    UpgradeOutcome,
    UpgradeReport,
    backup_state,
    candidate,
    parse_tag,
    run_resume_only,
    run_upgrade,
)

NOW = datetime(2026, 11, 30, 3, 0, 5, tzinfo=UTC)
UV = Path("/", "opt", "fake", "uv")
ROTA = Path("/", "opt", "fake", "rota")
OLD = "0.26.5"
NEW = "0.27.0"
GOOD = Release(tag="v0.27.0", draft=False, prerelease=False, author=RELEASE_AUTHOR)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


@pytest.fixture(autouse=True)
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = t\n\temail = t@example.com\n[init]\n\tdefaultBranch = main\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-11-01T00:00:00+00:00")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-11-01T00:00:00+00:00")


@dataclass
class Repos:
    origin: Path
    work: Path
    hub: Path

    def commit(self, name: str) -> str:
        (self.work / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
        git(self.work, "add", ".")
        git(self.work, "commit", "-qm", name)
        return git(self.work, "rev-parse", "HEAD")

    def release_tag(self, tag: str) -> str:
        """Commit on main, tag it and push both to origin."""
        sha = self.commit(tag)
        git(self.work, "tag", tag)
        git(self.work, "push", "-q", "origin", "main", tag)
        return sha

    def side_tag(self, tag: str) -> None:
        """Tag a commit that is not on main and push only the tag."""
        git(self.work, "checkout", "-q", "-b", f"side-{tag}")
        self.commit(f"side-{tag}")
        git(self.work, "tag", tag)
        git(self.work, "push", "-q", "origin", tag)
        git(self.work, "checkout", "-q", "main")

    def move_tag(self, tag: str) -> None:
        """Move a tag on origin to a new main commit."""
        self.commit(f"moved-{tag}")
        git(self.work, "tag", "-f", tag)
        git(self.work, "push", "-q", "-f", "origin", "main", tag)


@pytest.fixture
def repos(tmp_path: Path) -> Repos:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    result = Repos(origin=origin, work=work, hub=tmp_path / "hub")
    result.commit("base")
    git(work, "tag", f"v{OLD}")
    git(work, "push", "-q", "origin", "main", f"v{OLD}")
    subprocess.run(["git", "clone", "-q", str(origin), str(result.hub)], check=True)
    return result


@pytest.fixture
def rota_home(tmp_path: Path) -> Path:
    path = tmp_path / "home" / ".rota"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def conn(rota_home: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(rota_home / "state.db")
    yield connection
    connection.close()


@dataclass
class Call:
    args: list[str]
    timeout: float
    input: str | None


ALLOW_COMMAND = "git status"
DENY_COMMAND = "git push --force origin main"
DENY_OUTPUT = json.dumps(
    {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Git 강제 푸시는 차단합니다.",
        }
    }
)


@dataclass
class FakeRunner:
    """uv and the installed rota. `broken` maps a version to the check it fails."""

    db: Path
    installed: str = OLD
    calls: list[Call] = field(default_factory=list)
    fail_install: set[str] = field(default_factory=set)
    timeout_install: set[str] = field(default_factory=set)
    broken: dict[str, str] = field(default_factory=dict)
    migrate: dict[str, int] = field(default_factory=dict)
    launchctl: int | Exception = 0
    # A result for one agent label, over launchctl, e.g. {"rota.relay": 113}.
    launchctl_for: dict[str, int | Exception] = field(default_factory=dict)

    def __call__(
        self, args: Sequence[str], *, timeout: float, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        args = list(args)
        self.calls.append(Call(args=args, timeout=timeout, input=input))
        if args[0] == "/bin/launchctl":
            label = args[-1].rsplit("/", 1)[-1]
            result = self.launchctl_for.get(label, self.launchctl)
            if isinstance(result, Exception):
                raise result
            return subprocess.CompletedProcess(args, result, "", "kill-said")
        if args[0] == str(UV):
            version = args[-1].rsplit("@v", 1)[1]
            if version in self.timeout_install:
                raise subprocess.TimeoutExpired(args, timeout)
            if version in self.fail_install:
                return subprocess.CompletedProcess(args, 1, "", "error: no such tag")
            self.installed = version
            return subprocess.CompletedProcess(args, 0, "", "Installed 1 executable\n")
        assert args[0] == str(ROTA), args
        broken = self.broken.get(self.installed)
        if args[1:] == ["--version"]:
            if broken == "version":
                return subprocess.CompletedProcess(args, 0, "rota 0.0.1\n", "")
            if broken == "version_timeout":
                raise subprocess.TimeoutExpired(args, timeout)
            return subprocess.CompletedProcess(args, 0, f"rota {self.installed}\n", "")
        if args[1:] == ["versions"]:
            if self.installed in self.migrate:
                with sqlite3.connect(self.db) as other:
                    other.execute(
                        f"PRAGMA user_version = {self.migrate[self.installed]}"
                    )
                other.close()
            if broken == "versions":
                return subprocess.CompletedProcess(args, 64, "{}\n", "")
            if broken == "versions_other":
                installed = "0.0.1"
            else:
                installed = self.installed
            body = {"ok": True, "rota": {"installed": installed, "latest": installed}}
            return subprocess.CompletedProcess(args, 0, json.dumps(body) + "\n", "")
        if args[1:] == ["hook", "pre-bash"]:
            command = json.loads(input or "{}")["tool_input"]["command"]
            if broken == "guard_closed":
                return subprocess.CompletedProcess(args, 0, DENY_OUTPUT + "\n", "")
            if broken == "guard_open":
                return subprocess.CompletedProcess(args, 0, "", "")
            if command == DENY_COMMAND:
                return subprocess.CompletedProcess(args, 0, DENY_OUTPUT + "\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)

    def uv_calls(self) -> list[Call]:
        return [call for call in self.calls if call.args[0] == str(UV)]


class FakeReleases:
    def __init__(self) -> None:
        self.answers: dict[str, Release | None | Exception] = {"v0.27.0": GOOD}
        self.calls: list[str] = []

    def __call__(self, tag: str) -> Release | None:
        self.calls.append(tag)
        answer = self.answers.get(tag)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Clock:
    def __init__(self) -> None:
        self.value = NOW

    def __call__(self) -> datetime:
        return self.value


@dataclass
class World:
    repos: Repos
    rota_home: Path
    conn: sqlite3.Connection
    runner: FakeRunner
    releases: FakeReleases
    clock: Clock
    uv: Path | None = UV
    rota: Path | None = ROTA
    uid: int | None = None

    def env(self) -> UpgradeEnv:
        return UpgradeEnv(
            rota_home=self.rota_home,
            hub=self.repos.hub,
            uv=self.uv,
            rota=self.rota,
            installed_version=self.runner.installed,
            run=self.runner,
            release=self.releases,
            now=self.clock,
            uid=self.uid,
        )

    def run(
        self,
        *,
        auto: bool = True,
        enabled: bool = True,
        tag: str | None = None,
        dry_run: bool = False,
    ) -> UpgradeReport:
        return run_upgrade(
            self.conn,
            self.env(),
            auto=auto,
            enabled=enabled,
            tag=tag,
            dry_run=dry_run,
        )

    @property
    def record_path(self) -> Path:
        return self.rota_home / "upgrade.json"

    def record(self) -> dict:
        return json.loads(self.record_path.read_text(encoding="utf-8"))

    def pauses(self) -> list[str]:
        return [pause.reason for pause in store.list_pauses(self.conn)]


@pytest.fixture
def world(repos: Repos, rota_home: Path, conn: sqlite3.Connection) -> World:
    return World(
        repos=repos,
        rota_home=rota_home,
        conn=conn,
        runner=FakeRunner(db=rota_home / "state.db"),
        releases=FakeReleases(),
        clock=Clock(),
    )


def add_task(conn: sqlite3.Connection, task_id: str, state: TaskState) -> None:
    store.insert_task(
        conn,
        Task(
            id=task_id,
            target="other",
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


def user_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def install_args(world: World, tag: str) -> list[str]:
    return [
        str(UV),
        "tool",
        "install",
        "--reinstall",
        f"rota @ git+file://{world.repos.hub}@{tag}",
    ]


@pytest.fixture
def held() -> Iterator[list]:
    """Open files whose flock a test holds until the end of the test."""
    streams: list = []
    yield streams
    for stream in streams:
        stream.close()


def hold(held: list, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a")
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    held.append(stream)


# Constants and helpers


def test_the_constants_match_the_design() -> None:
    assert TAG_PATTERN == r"v[0-9]+\.[0-9]+\.[0-9]+"
    assert PAUSE_REASON == "upgrade"
    assert RELEASE_AUTHOR == "github-actions[bot]"
    assert INSTALL_TIMEOUT_SEC == 300
    assert CHECK_TIMEOUT_SEC == 60
    assert BUSY_TIMEOUT == timedelta(hours=2)
    assert BUSY_RETRY == timedelta(minutes=30)
    assert BACKUP_KEEP == 10
    assert ACTIVE_STATES == (
        TaskState.RESERVED,
        TaskState.RUNNING,
        TaskState.GATING,
        TaskState.REVIEWING,
    )
    # reviewing has no rota process: only the next session can move it on
    assert RESUME_BLOCKING_STATES == (
        TaskState.RESERVED,
        TaskState.RUNNING,
        TaskState.GATING,
    )
    assert {outcome.value: code for outcome, code in EXIT_CODES.items()} == {
        "none": 0,
        "disabled": 0,
        "busy": 0,
        "ready": 0,
        "installed": 0,
        "refused": 20,
        "rolled_back": 20,
        "failed": 70,
    }


def test_the_environment_has_no_notifier() -> None:
    # ADR 0051: upgrade results stay in upgrade.json and the events table only.
    assert "notify" not in {item.name for item in dataclasses.fields(UpgradeEnv)}


@pytest.mark.parametrize(
    ("tag", "numbers"),
    [("v0.27.0", (0, 27, 0)), ("v1.2.3", (1, 2, 3)), ("v10.0.12", (10, 0, 12))],
)
def test_parse_tag_reads_the_numbers(tag: str, numbers: tuple[int, int, int]) -> None:
    assert parse_tag(tag) == numbers


@pytest.mark.parametrize(
    "tag", ["0.27.0", "v0.27", "v0.27.0-rc1", "v0.27.0 ", "va.b.c", "", "V0.27.0"]
)
def test_parse_tag_refuses_other_names(tag: str) -> None:
    with pytest.raises(ValueError):
        parse_tag(tag)


def test_candidate_is_the_largest_tag_above_the_installed_version() -> None:
    tags = ["v0.26.5", "v0.9.0", "v0.27.0", "v0.10.0", "v0.27.1", "v0.27.0-rc1", "x"]
    assert candidate(tags, "0.26.5") == "v0.27.1"
    assert candidate(["v0.9.0", "v0.10.0"], "0.9.0") == "v0.10.0"
    assert candidate(tags, "0.27.1") is None
    assert candidate([], "0.26.5") is None
    assert candidate(["v1.0.0-rc1", "v2"], "0.1.0") is None


# Before the lock


def test_auto_when_disabled_touches_nothing(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    report = world.run(auto=True, enabled=False)
    assert report.outcome is UpgradeOutcome.DISABLED
    assert report.previous == OLD
    assert report.started_at == NOW.isoformat()
    assert not world.record_path.exists()
    assert not (world.rota_home / "upgrade.lock").exists()
    assert "v0.27.0" not in git(world.repos.hub, "tag", "--list")
    assert world.runner.calls == [] and world.releases.calls == []


def test_a_manual_run_ignores_the_auto_switch(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    report = world.run(auto=False, enabled=False)
    assert report.outcome is UpgradeOutcome.INSTALLED


@pytest.mark.parametrize(
    ("missing", "reason"), [("uv", "uv_missing"), ("rota", "rota_missing")]
)
def test_a_missing_tool_fails_without_a_pause(
    world: World, missing: str, reason: str
) -> None:
    world.repos.release_tag("v0.27.0")
    setattr(world, missing, None)
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.FAILED, reason)
    assert world.pauses() == []
    assert not world.record_path.exists()
    assert world.runner.calls == []


def test_a_held_lock_is_busy_without_a_record(world: World, held: list) -> None:
    world.repos.release_tag("v0.27.0")
    hold(held, world.rota_home / "upgrade.lock")
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.BUSY, "locked")
    assert not world.record_path.exists()
    assert world.pauses() == []
    assert world.runner.calls == []


def test_an_invalid_tag_raises_before_anything(world: World) -> None:
    with pytest.raises(ValueError):
        world.run(auto=False, tag="0.27.0")
    assert not world.record_path.exists()
    assert not (world.rota_home / "upgrade.lock").exists()


# Fetch and candidate


def test_no_new_tag_is_none_and_fast_forwards_the_hub(world: World) -> None:
    head = world.repos.commit("untagged")
    git(world.repos.work, "push", "-q", "origin", "main")
    report = world.run()
    assert report.outcome is UpgradeOutcome.NONE
    assert report.tag is None
    assert report.hub_updated is True
    assert git(world.repos.hub, "rev-parse", "HEAD") == head
    assert world.record()["last"]["outcome"] == "none"
    assert world.record()["installed_at"] is None
    assert world.runner.calls == []


def test_a_moved_tag_is_refused_as_a_mismatch(world: World) -> None:
    world.repos.move_tag(f"v{OLD}")
    world.repos.release_tag("v0.27.0")
    report = world.run()
    assert (report.outcome, report.reason, report.tag) == (
        UpgradeOutcome.REFUSED,
        "tag_mismatch",
        None,
    )
    assert world.runner.calls == []
    assert world.record()["last"]["reason"] == "tag_mismatch"


def test_a_failed_fetch_is_busy(world: World) -> None:
    git(
        world.repos.hub,
        "remote",
        "set-url",
        "origin",
        str(world.repos.origin) + "-gone",
    )
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.BUSY, "fetch_failed")


def test_the_largest_new_tag_is_the_candidate(world: World) -> None:
    world.repos.release_tag("v0.26.6")
    world.repos.release_tag("v0.27.0")
    report = world.run()
    assert (report.outcome, report.tag) == (UpgradeOutcome.INSTALLED, "v0.27.0")
    assert world.runner.uv_calls()[0].args == install_args(world, "v0.27.0")


def test_a_named_tag_must_exist_and_be_newer(world: World) -> None:
    world.repos.release_tag("v0.26.6")
    world.repos.release_tag("v0.27.0")
    missing = world.run(auto=False, tag="v0.30.0")
    assert (missing.outcome, missing.reason) == (UpgradeOutcome.REFUSED, "no_tag")
    older = world.run(auto=False, tag=f"v{OLD}")
    assert (older.outcome, older.reason) == (UpgradeOutcome.REFUSED, "not_newer")
    world.releases.answers["v0.26.6"] = Release(
        tag="v0.26.6", draft=False, prerelease=False, author=RELEASE_AUTHOR
    )
    named = world.run(auto=False, tag="v0.26.6")
    assert (named.outcome, named.tag) == (UpgradeOutcome.INSTALLED, "v0.26.6")
    assert world.runner.uv_calls()[0].args == install_args(world, "v0.26.6")


# Candidate checks


def test_a_tag_off_main_is_refused(world: World) -> None:
    world.repos.side_tag("v0.27.0")
    report = world.run()
    assert (report.outcome, report.reason, report.tag) == (
        UpgradeOutcome.REFUSED,
        "not_on_main",
        "v0.27.0",
    )
    assert world.record()["tags"]["v0.27.0"] == {
        "outcome": "refused",
        "reason": "not_on_main",
        "at": NOW.isoformat(),
    }
    assert world.runner.calls == []


def test_a_tag_reached_only_through_a_second_parent_is_off_main(world: World) -> None:
    git(world.repos.work, "checkout", "-q", "-b", "feature")
    world.repos.commit("feature")
    git(world.repos.work, "tag", "v0.27.0")
    git(world.repos.work, "checkout", "-q", "main")
    world.repos.commit("main-side")
    git(world.repos.work, "merge", "-q", "--no-ff", "-m", "merge", "feature")
    git(world.repos.work, "push", "-q", "origin", "main", "v0.27.0")
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.REFUSED, "not_on_main")


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (None, "no_release"),
        (
            Release(tag="v0.27.0", draft=True, prerelease=False, author=RELEASE_AUTHOR),
            "draft",
        ),
        (
            Release(tag="v0.27.0", draft=False, prerelease=True, author=RELEASE_AUTHOR),
            "draft",
        ),
        (
            Release(tag="v0.27.0", draft=False, prerelease=False, author="2muni"),
            "release_author",
        ),
        (
            Release(
                tag="v0.27.0",
                draft=False,
                prerelease=False,
                author="2muni-labs-agent[bot]",
            ),
            "release_author",
        ),
    ],
)
def test_a_tag_without_a_workflow_release_is_refused(
    world: World, answer: Release | None, reason: str
) -> None:
    world.repos.release_tag("v0.27.0")
    world.releases.answers["v0.27.0"] = answer
    report = world.run()
    assert (report.outcome, report.reason, report.tag) == (
        UpgradeOutcome.REFUSED,
        reason,
        "v0.27.0",
    )
    assert world.releases.calls == ["v0.27.0"]
    assert world.record()["tags"]["v0.27.0"]["outcome"] == "refused"
    assert world.runner.calls == []
    assert world.pauses() == []


def test_a_failed_release_lookup_is_busy_and_not_recorded(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.releases.answers["v0.27.0"] = github.GitHubError("api: timeout")
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.BUSY, "release_lookup")
    assert "v0.27.0" not in world.record().get("tags", {})
    assert world.pauses() == []


def test_auto_skips_a_refused_tag_but_a_named_run_retries_it(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.releases.answers["v0.27.0"] = None
    assert world.run().outcome is UpgradeOutcome.REFUSED
    world.releases.calls.clear()
    skipped = world.run()
    assert (skipped.outcome, skipped.skipped_tag) == (UpgradeOutcome.NONE, "v0.27.0")
    assert world.releases.calls == []
    world.releases.answers["v0.27.0"] = GOOD
    retried = world.run(auto=False, tag="v0.27.0")
    assert retried.outcome is UpgradeOutcome.INSTALLED


def test_auto_skips_a_rolled_back_tag(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.runner.broken[NEW] = "guard_open"
    assert world.run().outcome is UpgradeOutcome.ROLLED_BACK
    world.runner.calls.clear()
    skipped = world.run()
    assert (skipped.outcome, skipped.skipped_tag) == (UpgradeOutcome.NONE, "v0.27.0")
    assert world.runner.calls == []


# Idle check


@pytest.mark.parametrize("state", list(ACTIVE_STATES))
def test_an_active_task_keeps_the_pause_and_is_busy(
    world: World, state: TaskState
) -> None:
    world.repos.release_tag("v0.27.0")
    add_task(world.conn, "m-a", state)
    report = world.run()
    assert (report.outcome, report.reason, report.tag) == (
        UpgradeOutcome.BUSY,
        "tasks",
        "v0.27.0",
    )
    assert world.pauses() == [PAUSE_REASON]
    assert world.runner.calls == []
    assert report.hub_updated is True


@pytest.mark.parametrize(
    "state",
    [
        TaskState.QUEUED,
        TaskState.PREPARED,
        TaskState.JUDGING,
        TaskState.READY,
        TaskState.BLOCKED,
    ],
)
def test_an_inactive_task_does_not_block(world: World, state: TaskState) -> None:
    world.repos.release_tag("v0.27.0")
    add_task(world.conn, "m-a", state)
    assert world.run().outcome is UpgradeOutcome.INSTALLED


@pytest.mark.parametrize(
    "lock", ["agents.json.lock", "sample/fulltest/lock", "sample/explore/q1.lock"]
)
def test_a_held_maintenance_lock_is_busy(world: World, held: list, lock: str) -> None:
    world.repos.release_tag("v0.27.0")
    hold(held, world.rota_home / lock)
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.BUSY, "locks")
    assert world.pauses() == [PAUSE_REASON]
    assert world.runner.calls == []


def test_lock_files_nobody_holds_do_not_block(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    for lock in (
        "agents.json.lock",
        "sample/fulltest/lock",
        "sample/explore/.slots.lock",
    ):
        path = world.rota_home / lock
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    assert world.run().outcome is UpgradeOutcome.INSTALLED


def test_tasks_are_reported_before_locks(world: World, held: list) -> None:
    world.repos.release_tag("v0.27.0")
    add_task(world.conn, "m-a", TaskState.RUNNING)
    hold(held, world.rota_home / "agents.json.lock")
    assert world.run().reason == "tasks"


def test_the_pause_times_out_after_two_hours(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    add_task(world.conn, "m-a", TaskState.RUNNING)
    assert world.run().reason == "tasks"
    world.clock.value = NOW + BUSY_TIMEOUT - timedelta(seconds=1)
    assert world.run().reason == "tasks"
    assert [pause.since for pause in store.list_pauses(world.conn)] == [NOW.isoformat()]
    world.clock.value = NOW + BUSY_TIMEOUT
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.BUSY, "busy_timeout")
    assert world.pauses() == []
    assert world.record()["tags"]["v0.27.0"] == {
        "outcome": "busy_timeout",
        "reason": "busy_timeout",
        "at": (NOW + BUSY_TIMEOUT).isoformat(),
    }


def test_auto_retries_a_busy_timeout_after_thirty_minutes(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    add_task(world.conn, "m-a", TaskState.RUNNING)
    world.run()
    world.clock.value = NOW + BUSY_TIMEOUT
    assert world.run().reason == "busy_timeout"
    world.clock.value = NOW + BUSY_TIMEOUT + BUSY_RETRY - timedelta(seconds=1)
    skipped = world.run()
    assert (skipped.outcome, skipped.skipped_tag) == (UpgradeOutcome.NONE, "v0.27.0")
    assert world.pauses() == []
    world.clock.value = NOW + BUSY_TIMEOUT + BUSY_RETRY
    retried = world.run()
    assert (retried.outcome, retried.reason) == (UpgradeOutcome.BUSY, "tasks")
    assert world.pauses() == [PAUSE_REASON]


def test_an_existing_pause_keeps_its_start(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    earlier = (NOW - BUSY_TIMEOUT).isoformat()
    store.add_pause(world.conn, PAUSE_REASON, since=earlier)
    add_task(world.conn, "m-a", TaskState.GATING)
    assert world.run().reason == "busy_timeout"


# Dry run


def test_a_dry_run_reports_ready_without_side_effects(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    head = git(world.repos.hub, "rev-parse", "HEAD")
    report = world.run(dry_run=True)
    assert (report.outcome, report.tag) == (UpgradeOutcome.READY, "v0.27.0")
    assert report.hub_updated is False
    assert git(world.repos.hub, "rev-parse", "HEAD") == head
    assert world.pauses() == []
    assert not world.record_path.exists()
    assert world.runner.calls == []
    assert not (world.rota_home / "backups").exists()


def test_a_busy_dry_run_adds_no_pause(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    add_task(world.conn, "m-a", TaskState.REVIEWING)
    report = world.run(dry_run=True)
    assert (report.outcome, report.reason) == (UpgradeOutcome.BUSY, "tasks")
    assert world.pauses() == []
    assert not world.record_path.exists()


# Install


def test_an_install_backs_up_installs_checks_and_records(world: World) -> None:
    sha = world.repos.release_tag("v0.27.0")
    world.conn.execute("PRAGMA user_version = 9")
    add_task(world.conn, "m-done", TaskState.CLOSED)
    report = world.run()
    assert report == UpgradeReport(
        outcome=UpgradeOutcome.INSTALLED,
        previous=OLD,
        started_at=NOW.isoformat(),
        tag="v0.27.0",
        backup=report.backup,
        hub_updated=True,
    )
    assert EXIT_CODES[report.outcome] == 0
    backup = Path(report.backup or "")
    assert (
        backup == world.rota_home / "backups" / "state.pre-v0.27.0.20261130T030005Z.db"
    )
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    with sqlite3.connect(backup) as copy:
        assert copy.execute("PRAGMA user_version").fetchone()[0] == 9
        assert copy.execute("SELECT id FROM tasks").fetchall() == [("m-done",)]
        assert copy.execute("SELECT reason FROM pauses").fetchall() == [(PAUSE_REASON,)]
    copy.close()
    calls = world.runner.calls
    assert calls[0] == Call(install_args(world, "v0.27.0"), INSTALL_TIMEOUT_SEC, None)
    assert [call.args for call in calls[1:3]] == [
        [str(ROTA), "--version"],
        [str(ROTA), "versions"],
    ]
    guard = calls[3:]
    assert [call.args for call in guard] == [[str(ROTA), "hook", "pre-bash"]] * 2
    commands = sorted(
        json.loads(call.input or "")["tool_input"]["command"] for call in guard
    )
    assert commands == sorted([ALLOW_COMMAND, DENY_COMMAND])
    for call in guard:
        payload = json.loads(call.input or "")
        assert payload["tool_name"] == "Bash"
        assert payload["hook_event_name"] == "PreToolUse"
    assert {call.timeout for call in calls[1:]} == {CHECK_TIMEOUT_SEC}
    assert world.pauses() == []
    record = world.record()
    assert record["installed_at"] == NOW.isoformat()
    assert record["last"]["outcome"] == "installed"
    assert record["last"]["tag"] == "v0.27.0"
    assert git(world.repos.hub, "rev-parse", "HEAD") == sha


def test_the_backup_keeps_the_newest_ten_of_its_own_files(world: World) -> None:
    backups = world.rota_home / "backups"
    backups.mkdir()
    for day in range(1, 12):
        (backups / f"state.pre-v0.26.{day}.202611{day:02d}T000000Z.db").write_text("")
    (backups / "manual.db").write_text("")
    path = backup_state(world.conn, backups, version=NEW, now=NOW)
    assert path.name == "state.pre-v0.27.0.20261130T030005Z.db"
    kept = sorted(p.name for p in backups.iterdir())
    assert "manual.db" in kept
    own = [name for name in kept if name.startswith("state.pre-v")]
    assert len(own) == BACKUP_KEEP
    assert path.name in own
    assert "state.pre-v0.26.1.20261101T000000Z.db" not in own
    assert "state.pre-v0.26.2.20261102T000000Z.db" not in own


def test_backup_creates_its_directory(world: World) -> None:
    path = backup_state(
        world.conn, world.rota_home / "new" / "backups", version=NEW, now=NOW
    )
    assert path.exists()


# Rollback


@pytest.mark.parametrize(
    ("broken", "reason"),
    [
        ("version", "check_version"),
        ("version_timeout", "check_version"),
        ("versions", "check_versions"),
        ("versions_other", "check_versions"),
        ("guard_open", "check_guard"),
        ("guard_closed", "check_guard"),
    ],
)
def test_a_failed_check_rolls_back(world: World, broken: str, reason: str) -> None:
    world.repos.release_tag("v0.27.0")
    world.runner.broken[NEW] = broken
    report = world.run()
    assert (report.outcome, report.reason, report.tag) == (
        UpgradeOutcome.ROLLED_BACK,
        reason,
        "v0.27.0",
    )
    assert EXIT_CODES[report.outcome] == 20
    assert [call.args for call in world.runner.uv_calls()] == [
        install_args(world, "v0.27.0"),
        install_args(world, f"v{OLD}"),
    ]
    assert world.runner.installed == OLD
    assert world.pauses() == []
    assert world.record()["tags"]["v0.27.0"] == {
        "outcome": "rolled_back",
        "reason": reason,
        "at": NOW.isoformat(),
    }
    assert world.record()["installed_at"] is None
    assert report.restored_db is False


@pytest.mark.parametrize("how", ["fail", "timeout"])
def test_a_failed_install_rolls_back(world: World, how: str) -> None:
    world.repos.release_tag("v0.27.0")
    if how == "fail":
        world.runner.fail_install.add(NEW)
    else:
        world.runner.timeout_install.add(NEW)
    report = world.run()
    assert (report.outcome, report.reason) == (
        UpgradeOutcome.ROLLED_BACK,
        "install_failed",
    )
    assert [call.args for call in world.runner.uv_calls()] == [
        install_args(world, "v0.27.0"),
        install_args(world, f"v{OLD}"),
    ]
    assert world.pauses() == []


def test_a_migrated_database_is_restored_on_rollback(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.conn.execute("PRAGMA user_version = 9")
    world.runner.migrate[NEW] = 10
    world.runner.broken[NEW] = "guard_open"
    report = world.run()
    assert report.outcome is UpgradeOutcome.ROLLED_BACK
    assert report.restored_db is True
    assert user_version(world.conn) == 9
    assert world.pauses() == []


def test_an_unmigrated_database_is_not_restored(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.runner.broken[NEW] = "guard_open"
    add_task(world.conn, "m-kept", TaskState.CLOSED)
    report = world.run()
    assert report.restored_db is False
    assert [row[0] for row in world.conn.execute("SELECT id FROM tasks")] == ["m-kept"]


@pytest.mark.parametrize("how", ["install", "version"])
def test_a_failed_rollback_fails_and_keeps_the_pause(world: World, how: str) -> None:
    world.repos.release_tag("v0.27.0")
    world.runner.broken[NEW] = "guard_open"
    if how == "install":
        world.runner.fail_install.add(OLD)
    else:
        world.runner.broken[OLD] = "version"
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.FAILED, "check_guard")
    assert EXIT_CODES[report.outcome] == 70
    assert world.pauses() == [PAUSE_REASON]
    assert world.record()["tags"]["v0.27.0"]["outcome"] == "failed"
    assert world.record()["last"]["outcome"] == "failed"


# Record file and hub


def test_the_record_keeps_other_tags_and_the_last_install(world: World) -> None:
    world.record_path.write_text(
        json.dumps(
            {
                "last": {"outcome": "installed"},
                "installed_at": "2026-11-01T00:00:00+00:00",
                "tags": {
                    "v0.26.9": {"outcome": "refused", "reason": "draft", "at": "x"}
                },
            }
        ),
        encoding="utf-8",
    )
    world.repos.release_tag("v0.27.0")
    world.releases.answers["v0.27.0"] = None
    world.run()
    record = world.record()
    assert record["installed_at"] == "2026-11-01T00:00:00+00:00"
    assert set(record["tags"]) == {"v0.26.9", "v0.27.0"}


@pytest.mark.parametrize("text", ["{", "[]", '{"tags": 3}'])
def test_a_broken_record_counts_as_empty(world: World, text: str) -> None:
    world.record_path.write_text(text, encoding="utf-8")
    world.repos.release_tag("v0.27.0")
    assert world.run().outcome is UpgradeOutcome.INSTALLED
    assert world.record()["tags"] == {}
    assert world.record()["installed_at"] == NOW.isoformat()


def test_the_record_leaves_no_temporary_file(world: World) -> None:
    world.run()
    names = sorted(path.name for path in world.rota_home.iterdir() if path.is_file())
    assert "upgrade.json" in names
    assert all(not name.startswith("tmp") for name in names)


def test_a_hub_on_another_branch_is_not_fast_forwarded(world: World) -> None:
    git(world.repos.hub, "checkout", "-q", "-b", "local")
    head = git(world.repos.hub, "rev-parse", "HEAD")
    world.repos.commit("untagged")
    git(world.repos.work, "push", "-q", "origin", "main")
    report = world.run()
    assert report.outcome is UpgradeOutcome.NONE
    assert report.hub_updated is False
    assert git(world.repos.hub, "rev-parse", "HEAD") == head


def test_a_dirty_hub_is_not_fast_forwarded(world: World) -> None:
    (world.repos.hub / "base.txt").write_text("changed\n", encoding="utf-8")
    world.repos.commit("untagged")
    git(world.repos.work, "push", "-q", "origin", "main")
    report = world.run()
    assert report.hub_updated is False
    assert (world.repos.hub / "base.txt").read_text(encoding="utf-8") == "changed\n"


def test_a_diverged_hub_is_left_alone(world: World) -> None:
    (world.repos.hub / "local.txt").write_text("l\n", encoding="utf-8")
    git(world.repos.hub, "add", ".")
    git(world.repos.hub, "commit", "-qm", "local")
    head = git(world.repos.hub, "rev-parse", "HEAD")
    world.repos.commit("untagged")
    git(world.repos.work, "push", "-q", "origin", "main")
    report = world.run()
    assert report.outcome is UpgradeOutcome.NONE
    assert report.hub_updated is False
    assert git(world.repos.hub, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("reason", ["not_on_main", "rolled_back"])
def test_the_hub_is_not_fast_forwarded_after_a_refusal_or_rollback(
    world: World, reason: str
) -> None:
    if reason == "not_on_main":
        world.repos.side_tag("v0.27.0")
        world.repos.commit("untagged")
        git(world.repos.work, "push", "-q", "origin", "main")
    else:
        world.repos.release_tag("v0.27.0")
        world.runner.broken[NEW] = "guard_open"
    head = git(world.repos.hub, "rev-parse", "HEAD")
    report = world.run()
    assert report.hub_updated is False
    assert git(world.repos.hub, "rev-parse", "HEAD") == head


def test_the_lock_is_released_after_a_run(world: World) -> None:
    world.run()
    with (world.rota_home / "upgrade.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


# Workspace server restart (m-ws-service)

KILL = ["/bin/launchctl", "kill", "TERM", "gui/501/rota.workspace"]
RELAY_KILL = ["/bin/launchctl", "kill", "TERM", "gui/501/rota.relay"]
BOTH = [Call(RELAY_KILL, 30, None), Call(KILL, 30, None)]


def kills(world: World) -> list[Call]:
    return [call for call in world.runner.calls if call.args[0] == "/bin/launchctl"]


def test_an_install_restarts_the_workspace_server_last(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.uid = 501
    report = world.run()
    assert (report.outcome, report.relay_restart, report.workspace_restart) == (
        UpgradeOutcome.INSTALLED,
        "restarted",
        "restarted",
    )
    # The relay first, then the server; after the post-install checks, which
    # run the new rota.
    assert kills(world) == BOTH
    assert world.runner.calls[-2:] == BOTH
    assert EXIT_CODES[report.outcome] == 0


def test_a_rollback_restarts_the_workspace_server_too(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.runner.broken[NEW] = "versions"
    world.uid = 501
    report = world.run()
    assert (
        report.outcome,
        report.reason,
        report.relay_restart,
        report.workspace_restart,
    ) == (
        UpgradeOutcome.ROLLED_BACK,
        "check_versions",
        "restarted",
        "restarted",
    )
    assert kills(world) == BOTH
    assert world.runner.calls[-2:] == BOTH
    assert EXIT_CODES[report.outcome] == 20


def test_restarts_go_through_service_restart_agent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # m-relay-restart-dedupe: one restart helper in service.py.
    assert not hasattr(upgrade, "_restart_agent")
    seen: list[tuple[list[str], object]] = []

    def spy(argv: Sequence[str], *, run: object = None, timeout: object = None) -> str:
        seen.append((list(argv), timeout))
        return "restarted"

    monkeypatch.setattr(upgrade.service, "restart_agent", spy)
    world.repos.release_tag("v0.27.0")
    world.uid = 501
    report = world.run()
    assert (report.relay_restart, report.workspace_restart) == (
        "restarted",
        "restarted",
    )
    assert seen == [(RELAY_KILL, 30), (KILL, 30)]
    assert kills(world) == []


@pytest.mark.parametrize(
    ("result", "restart"),
    [
        (113, "not_loaded"),
        (5, "failed"),
        (OSError("kill-said"), "failed"),
        (subprocess.TimeoutExpired(KILL, 30), "failed"),
    ],
)
def test_a_restart_result_never_changes_the_outcome(
    world: World, result: int | Exception, restart: str
) -> None:
    world.repos.release_tag("v0.27.0")
    world.uid = 501
    world.runner.launchctl = result
    report = world.run()
    assert report == UpgradeReport(
        outcome=UpgradeOutcome.INSTALLED,
        previous=OLD,
        started_at=NOW.isoformat(),
        tag="v0.27.0",
        backup=report.backup,
        hub_updated=True,
        relay_restart=restart,
        workspace_restart=restart,
    )
    assert world.pauses() == []
    assert world.record()["installed_at"] == NOW.isoformat()
    assert "kill-said" not in json.dumps(dataclasses.asdict(report))


@pytest.mark.parametrize(
    ("result", "restart"),
    [
        (113, "not_loaded"),
        (5, "failed"),
        (OSError("kill-said"), "failed"),
        (subprocess.TimeoutExpired(RELAY_KILL, 30), "failed"),
    ],
)
def test_a_failed_relay_restart_still_restarts_the_server(
    world: World, result: int | Exception, restart: str
) -> None:
    world.repos.release_tag("v0.27.0")
    world.uid = 501
    world.runner.launchctl_for["rota.relay"] = result
    report = world.run()
    assert (report.outcome, report.relay_restart, report.workspace_restart) == (
        UpgradeOutcome.INSTALLED,
        restart,
        "restarted",
    )
    assert kills(world) == BOTH
    assert "kill-said" not in json.dumps(dataclasses.asdict(report))


def test_a_failed_server_restart_keeps_the_relay_result(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.uid = 501
    world.runner.launchctl_for["rota.workspace"] = 113
    report = world.run()
    assert (report.relay_restart, report.workspace_restart) == (
        "restarted",
        "not_loaded",
    )
    assert kills(world) == BOTH


def test_the_record_keeps_the_restart_in_the_last_report_only(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.uid = 501
    world.run()
    record = world.record()
    assert record["last"]["relay_restart"] == "restarted"
    assert record["last"]["workspace_restart"] == "restarted"
    assert set(record) == {"last", "installed_at", "tags"}


def test_without_a_uid_nothing_is_restarted(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    report = world.run()
    assert report.outcome == UpgradeOutcome.INSTALLED
    assert (report.relay_restart, report.workspace_restart) == (None, None)
    assert kills(world) == []


def test_no_restart_when_nothing_is_installed(world: World) -> None:
    world.uid = 501
    report = world.run()
    assert report.outcome == UpgradeOutcome.NONE
    assert (report.relay_restart, report.workspace_restart) == (None, None)
    assert kills(world) == []


def test_no_restart_when_refused(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.releases.answers["v0.27.0"] = None
    world.uid = 501
    report = world.run()
    assert (report.outcome, report.reason) == (UpgradeOutcome.REFUSED, "no_release")
    assert (report.relay_restart, report.workspace_restart) == (None, None)
    assert kills(world) == []


def test_no_restart_when_busy_or_dry_run(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.uid = 501
    report = world.run(dry_run=True)
    assert report.outcome == UpgradeOutcome.READY
    add_task(world.conn, "m-a", TaskState.REVIEWING)
    busy = world.run()
    assert busy.outcome == UpgradeOutcome.BUSY
    assert (report.workspace_restart, busy.workspace_restart) == (None, None)
    assert (report.relay_restart, busy.relay_restart) == (None, None)
    assert kills(world) == []


def test_no_restart_when_disabled_or_failed(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.uid = 501
    disabled = world.run(enabled=False)
    assert disabled.outcome == UpgradeOutcome.DISABLED
    world.uv = None
    failed = world.run()
    assert (failed.outcome, failed.reason) == (UpgradeOutcome.FAILED, "uv_missing")
    assert (disabled.workspace_restart, failed.workspace_restart) == (None, None)
    assert (disabled.relay_restart, failed.relay_restart) == (None, None)
    assert kills(world) == []


def test_a_failed_rollback_does_not_restart(world: World) -> None:
    world.repos.release_tag("v0.27.0")
    world.runner.fail_install.update({NEW, OLD})
    world.uid = 501
    report = world.run()
    assert report.outcome == UpgradeOutcome.FAILED
    assert (report.relay_restart, report.workspace_restart) == (None, None)
    assert kills(world) == []


def test_resume_only_never_restarts(world: World) -> None:
    world.uid = 501
    report = run_resume_only(world.conn, world.env(), enabled=True)
    assert report.outcome == UpgradeOutcome.NONE
    assert (report.relay_restart, report.workspace_restart) == (None, None)
    assert kills(world) == []
