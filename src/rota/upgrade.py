"""Install a released rota tag when idle, check it and roll back (ADR 0033)."""

import fcntl
import json
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing, suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Final

from rota import github, service, store, terminal
from rota.models import TaskState

TAG_PATTERN: Final = r"v[0-9]+\.[0-9]+\.[0-9]+"
PAUSE_REASON: Final = "upgrade"
RELEASE_AUTHOR: Final = "github-actions[bot]"
INSTALL_TIMEOUT_SEC: Final = 300
CHECK_TIMEOUT_SEC: Final = 60
BUSY_TIMEOUT: Final = timedelta(hours=2)
BUSY_RETRY: Final = timedelta(minutes=30)
BACKUP_KEEP: Final = 10
RESUME_IDLE: Final = timedelta(minutes=10)
RESUME_IDLE_BUNDLE: Final = timedelta(minutes=1)
RESUME_CONFIRM: Final = timedelta(minutes=5)
TMUX_TIMEOUT_SEC: Final = 10
OPEN_TIMEOUT_SEC: Final = 120
PS: Final = "/bin/ps"
RULE_PATHS: Final = ("CLAUDE.md", "AGENTS.md", ".claude/", "config/")
_BACKUP_PATTERN: Final = rf"state\.pre-{TAG_PATTERN}\.([0-9]{{8}}T[0-9]{{6}}Z)\.db"
ACTIVE_STATES: Final = (
    TaskState.RESERVED,
    TaskState.RUNNING,
    TaskState.GATING,
    TaskState.REVIEWING,
)
# The states that block a main session resume (m-handoff-reviewing).
RESUME_BLOCKING_STATES: Final = (
    TaskState.RESERVED,
    TaskState.RUNNING,
    TaskState.GATING,
)


class UpgradeOutcome(StrEnum):
    """Outcome of one rota upgrade run."""

    NONE = "none"
    DISABLED = "disabled"
    BUSY = "busy"
    READY = "ready"
    INSTALLED = "installed"
    REFUSED = "refused"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"


EXIT_CODES: Final[Mapping[UpgradeOutcome, int]] = {
    UpgradeOutcome.NONE: 0,
    UpgradeOutcome.DISABLED: 0,
    UpgradeOutcome.BUSY: 0,
    UpgradeOutcome.READY: 0,
    UpgradeOutcome.INSTALLED: 0,
    UpgradeOutcome.REFUSED: 20,
    UpgradeOutcome.ROLLED_BACK: 20,
    UpgradeOutcome.FAILED: 70,
}


@dataclass(frozen=True, slots=True, kw_only=True)
class UpgradeReport:
    """What one rota upgrade run did."""

    outcome: UpgradeOutcome
    previous: str
    started_at: str
    reason: str | None = None
    tag: str | None = None
    skipped_tag: str | None = None
    backup: str | None = None
    restored_db: bool = False
    hub_updated: bool = False
    resumed: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    stuck: tuple[str, ...] = ()
    relay_restart: str | None = None
    workspace_restart: str | None = None


Runner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True, slots=True, kw_only=True)
class UpgradeEnv:
    """Everything run_upgrade touches outside state.db, the hub clone and rota_home."""

    rota_home: Path
    hub: Path
    uv: Path | None
    rota: Path | None
    installed_version: str
    run: Runner
    release: Callable[[str], github.Release | None]
    now: Callable[[], datetime]
    targets: tuple[str, ...] = ()
    tmux: Path | None = None
    uid: int | None = None


def parse_etime(text: str) -> timedelta:
    """Parse the elapsed time that ps -o etime= prints."""
    match = re.fullmatch(
        r"(?:(?:([0-9]+)-)?([0-9]{2}):)?([0-9]{2}):([0-9]{2})", text.strip()
    )
    if match is None:
        raise ValueError("Expected [[dd-]hh:]mm:ss")
    days, hours, minutes, seconds = (int(part or "0") for part in match.groups())
    if hours > 23 or minutes > 59 or seconds > 59:
        raise ValueError("Elapsed time component out of range")
    try:
        return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    except OverflowError as exc:
        raise ValueError("Elapsed time out of range") from exc


def rules_changed_at(hub: Path) -> datetime | None:
    """Return when origin/main last changed the hub rule files, first-parent."""
    result = _git(
        hub,
        "log",
        "-1",
        "--first-parent",
        "--format=%cI",
        "origin/main",
        "--",
        *RULE_PATHS,
    )
    timestamp = result.stdout.strip()
    if result.returncode == 0 and timestamp:
        with suppress(ValueError):
            return datetime.fromisoformat(timestamp)
    return None


def resume_due(
    conn: sqlite3.Connection,
    env: UpgradeEnv,
    target: str,
    *,
    installed_at: datetime | None,
    rules_at: datetime | None,
    now: datetime,
) -> bool:
    """Return whether the main session of target should be resumed now."""
    check = _resume_check(
        conn, env, target, installed_at=installed_at, rules_at=rules_at, now=now
    )
    return check == "due"


def _aware_timestamp(value: str | None) -> datetime | None:
    if value is not None:
        with suppress(TypeError, ValueError):
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is not None:
                return parsed
    return None


def _bundle_ended(conn: sqlite3.Connection, target: str, started: datetime) -> bool:
    events = conn.execute(
        """SELECT at FROM events WHERE kind = 'bundle_end' AND target = ?
        ORDER BY id DESC""",
        (target,),
    )
    for (at,) in events:
        ended = _aware_timestamp(at)
        if ended is not None and ended > started:
            return True
    return False


def _resume_check(
    conn: sqlite3.Connection,
    env: UpgradeEnv,
    target: str,
    *,
    installed_at: datetime | None,
    rules_at: datetime | None,
    now: datetime,
) -> str | None:
    """Return the resume decision for a main session."""
    if env.tmux is None or env.rota is None:
        return None
    root = env.rota_home / target
    expected_session = f"rota-{target}"
    try:
        record = terminal.load_record(terminal.record_path(root))
        if record is None or record.session != expected_session:
            return None
        tmux = [str(env.tmux)]
        if record.socket is not None:
            tmux.extend(["-S", record.socket])
        display = env.run(
            [
                *tmux,
                "display-message",
                "-p",
                "-t",
                record.main_pane,
                "#{session_name} #{pane_pid} #{pane_dead}",
            ],
            timeout=TMUX_TIMEOUT_SEC,
        )
        if display.returncode != 0:
            return None
        session, pid, dead = display.stdout.strip().split(" ")
        if (
            session != expected_session
            or re.fullmatch(r"[0-9]+", pid) is None
            or dead != "0"
        ):
            return None
        elapsed = env.run([PS, "-o", "etime=", "-p", pid], timeout=TMUX_TIMEOUT_SEC)
        if elapsed.returncode != 0:
            return None
        started = now - parse_etime(elapsed.stdout)
        stale = (installed_at is not None and started < installed_at) or (
            rules_at is not None and started < rules_at
        )
    except Exception:
        return None
    not_due = "stale" if stale else None
    try:
        bundle_ended = _bundle_ended(conn, target, started)
        if not stale and not bundle_ended:
            return None
        idle = RESUME_IDLE_BUNDLE if bundle_ended else RESUME_IDLE
        handoff = (root / "handoff.md").stat()
        if (
            not stat.S_ISREG(handoff.st_mode)
            or datetime.fromtimestamp(handoff.st_mtime, UTC) <= started
        ):
            return not_due
        wait = conn.execute(
            """SELECT kind, note, at FROM events
            WHERE kind IN ('wait_start', 'wait_end') AND target = ?
            ORDER BY id DESC LIMIT 1""",
            (target,),
        ).fetchone()
        if wait is None or wait[:2] != ("wait_start", "idle_prompt"):
            return not_due
        if now - datetime.fromisoformat(wait[2]) < idle:
            return not_due
        if store.list_tasks(conn, states=RESUME_BLOCKING_STATES, target=target):
            return not_due
        return "due"
    except Exception:
        return not_due


def check_stuck(conn: sqlite3.Connection, env: UpgradeEnv) -> tuple[str, ...]:
    """Record every automatic resume that never started a session."""
    stuck: list[str] = []
    for target in sorted(env.targets):
        with store.transaction(conn):
            # A newer start or stuck event supersedes the last spawn.
            event = conn.execute(
                """SELECT id, kind, at, note FROM events
                WHERE target = ? AND kind IN (
                    'resume_spawned', 'session_start', 'resume_stuck'
                )
                ORDER BY id DESC LIMIT 1""",
                (target,),
            ).fetchone()
            if event is None or event[1] != "resume_spawned":
                continue
            spawn_id, _, at, note = event
            try:
                spawned_at = datetime.fromisoformat(at)
            except ValueError, TypeError:
                continue
            if spawned_at.utcoffset() is None:
                continue
            now = env.now()
            if now - spawned_at < RESUME_CONFIRM:
                continue
            # The session can record session_start before rota open returns.
            if isinstance(note, str) and re.fullmatch(r"[0-9]+", note):
                with suppress(ValueError, OverflowError):
                    if store.session_started(conn, target=target, after_id=int(note)):
                        continue
            store.record_main_event(
                conn,
                kind="resume_stuck",
                target=target,
                actor="upgrade",
                at=now.isoformat(),
                note=str(spawn_id),
            )
        stuck.append(target)
    return tuple(stuck)


def resume_sessions(
    conn: sqlite3.Connection, env: UpgradeEnv, *, installed_at: datetime | None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Resume every due main session.

    Return the targets resumed and the targets whose stale session was left as it
    is, because a condition did not hold or rota open failed.
    """
    now = env.now()
    rules_at = rules_changed_at(env.hub)
    resumed: list[str] = []
    stale: list[str] = []
    for target in sorted(env.targets):
        check = _resume_check(
            conn, env, target, installed_at=installed_at, rules_at=rules_at, now=now
        )
        if check is None:
            continue
        if check == "due":
            before_open = None
            with suppress(Exception):
                before_open = store.max_event_id(conn)
            try:
                result = env.run(
                    [str(env.rota), "open", target, "--resume", "--no-attach"],
                    timeout=OPEN_TIMEOUT_SEC,
                )
            except Exception:
                result = None
            if result is not None and result.returncode == 0:
                with suppress(Exception):
                    store.record_main_event(
                        conn,
                        kind="resume_spawned",
                        target=target,
                        actor="upgrade",
                        at=env.now().isoformat(),
                        note=str(before_open) if before_open is not None else None,
                    )
                resumed.append(target)
                continue
        stale.append(target)
    return tuple(resumed), tuple(stale)


def parse_tag(tag: str) -> tuple[int, int, int]:
    """Return the version numbers of a vX.Y.Z tag."""
    if re.fullmatch(TAG_PATTERN, tag) is None:
        raise ValueError("Expected a vX.Y.Z tag")
    major, minor, patch = tag[1:].split(".")
    return int(major), int(minor), int(patch)


def candidate(tags: Iterable[str], installed: str) -> str | None:
    """Return the largest vX.Y.Z tag above the installed X.Y.Z version."""
    latest_version = parse_tag(f"v{installed}")
    latest_tag = None
    for tag in tags:
        try:
            version = parse_tag(tag)
        except ValueError:
            continue
        if version > latest_version:
            latest_version, latest_tag = version, tag
    return latest_tag


def backup_state(
    conn: sqlite3.Connection, directory: Path, *, version: str, now: datetime
) -> Path:
    """Copy state.db with the sqlite backup API and keep the newest backups."""
    parse_tag(f"v{version}")
    directory = directory.absolute()
    directory.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"state.pre-v{version}.{stamp}.db"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
        temporary.chmod(0o600)
        with closing(sqlite3.connect(temporary)) as backup:
            conn.backup(backup)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

    backups = []
    for entry in directory.iterdir():
        match = re.fullmatch(_BACKUP_PATTERN, entry.name)
        if match and entry.is_file(follow_symlinks=False):
            backups.append((match[1], entry))
    for _, old in sorted(backups, reverse=True)[BACKUP_KEEP:]:
        old.unlink()
    return path


def _git(hub: Path, *args: str) -> subprocess.CompletedProcess[str]:
    command = ["git", "-C", str(hub), *args]
    try:
        return subprocess.run(command, capture_output=True, text=True)
    except OSError:
        return subprocess.CompletedProcess(command, 1, "", "")


def _fast_forward(hub: Path) -> bool:
    branch = _git(hub, "branch", "--show-current")
    if branch.returncode != 0 or branch.stdout.strip() != "main":
        return False
    status = _git(hub, "status", "--porcelain")
    if status.returncode != 0 or status.stdout:
        return False
    return _git(hub, "merge", "--ff-only", "origin/main").returncode == 0


def _read_record(path: Path) -> tuple[str | None, dict[str, object]]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError, RecursionError:
        return None, {}
    if not isinstance(record, dict) or not isinstance(record.get("tags"), dict):
        return None, {}
    installed_at = record.get("installed_at")
    if installed_at is not None and not isinstance(installed_at, str):
        return None, {}
    return installed_at, record["tags"]


def _write_record(
    path: Path, report: UpgradeReport, installed_at: str | None, tags: dict[str, object]
) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(
                {"last": asdict(report), "installed_at": installed_at, "tags": tags},
                stream,
            )
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _skip_tag(entry: object, now: Callable[[], datetime]) -> bool:
    if not isinstance(entry, dict):
        return False
    outcome = entry.get("outcome")
    if outcome in (UpgradeOutcome.REFUSED, UpgradeOutcome.ROLLED_BACK):
        return True
    at = entry.get("at")
    if outcome != "busy_timeout" or not isinstance(at, str):
        return False
    try:
        retry_at = datetime.fromisoformat(at) + BUSY_RETRY
    except ValueError, OverflowError:
        return False
    return retry_at.utcoffset() is not None and now() < retry_at


def _refusal_reason(env: UpgradeEnv, tag: str) -> str | None:
    commit = _git(env.hub, "rev-parse", f"{tag}^{{commit}}")
    if commit.returncode != 0:
        return "not_on_main"
    main = _git(env.hub, "rev-list", "--first-parent", "origin/main")
    if main.returncode != 0 or commit.stdout.strip() not in main.stdout.splitlines():
        return "not_on_main"
    release = env.release(tag)
    if release is None:
        return "no_release"
    if release.draft or release.prerelease:
        return "draft"
    if release.author != RELEASE_AUTHOR:
        return "release_author"
    return None


def _busy_reason(conn: sqlite3.Connection, rota_home: Path) -> str | None:
    if store.list_tasks(conn, states=ACTIVE_STATES):
        return "tasks"
    locks = (
        rota_home / "agents.json.lock",
        *rota_home.glob("*/fulltest/lock"),
        *rota_home.glob("*/explore/*.lock"),
    )
    for path in locks:
        try:
            with path.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except FileNotFoundError:
            continue
        except OSError:
            return "locks"
    return None


def _command_output(
    run: Runner, args: list[str], *, timeout: float, input: str | None = None
) -> str | None:
    try:
        result = run(args, timeout=timeout, input=input)
    except subprocess.TimeoutExpired, OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _json_field(output: str | None, *path: str) -> object:
    if output is None:
        return None
    try:
        value = json.loads(output)
    except ValueError, RecursionError:
        return None
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _install(env: UpgradeEnv, tag: str) -> bool:
    return (
        _command_output(
            env.run,
            [
                str(env.uv),
                "tool",
                "install",
                "--reinstall",
                f"rota @ git+file://{env.hub}@{tag}",
            ],
            timeout=INSTALL_TIMEOUT_SEC,
        )
        is not None
    )


def _version_matches(env: UpgradeEnv, version: str) -> bool:
    return (
        _command_output(
            env.run, [str(env.rota), "--version"], timeout=CHECK_TIMEOUT_SEC
        )
        == f"rota {version}"
    )


def _post_install_check(env: UpgradeEnv, version: str) -> str | None:
    if not _version_matches(env, version):
        return "check_version"
    versions = _command_output(
        env.run, [str(env.rota), "versions"], timeout=CHECK_TIMEOUT_SEC
    )
    if _json_field(versions, "rota", "installed") != version:
        return "check_versions"

    def guard(command: str) -> str | None:
        return _command_output(
            env.run,
            [str(env.rota), "hook", "pre-bash"],
            timeout=CHECK_TIMEOUT_SEC,
            input=json.dumps(
                {
                    "session_id": "x",
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": command},
                    "cwd": "/tmp",
                }
            ),
        )

    if guard("git status") != "":
        return "check_guard"
    denied = guard("git push --force origin main")
    if _json_field(denied, "hookSpecificOutput", "permissionDecision") != "deny":
        return "check_guard"
    return None


def _user_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _install_and_check(
    conn: sqlite3.Connection, env: UpgradeEnv, report: UpgradeReport, tag: str
) -> UpgradeReport:
    version = tag[1:]
    try:
        backup = backup_state(
            conn, env.rota_home / "backups", version=version, now=env.now()
        )
    except OSError, sqlite3.Error:
        store.remove_pause(conn, PAUSE_REASON)
        return replace(report, outcome=UpgradeOutcome.FAILED, reason="backup_failed")
    previous_schema = _user_version(conn)
    report = replace(report, backup=str(backup))
    reason = (
        _post_install_check(env, version) if _install(env, tag) else "install_failed"
    )
    if reason is None:
        store.remove_pause(conn, PAUSE_REASON)
        return replace(report, outcome=UpgradeOutcome.INSTALLED)

    if not _install(env, f"v{report.previous}") or not _version_matches(
        env, report.previous
    ):
        return replace(report, outcome=UpgradeOutcome.FAILED, reason=reason)
    restored_db = _user_version(conn) > previous_schema
    if restored_db:
        try:
            with closing(
                sqlite3.connect(f"{backup.as_uri()}?mode=ro", uri=True)
            ) as source:
                source.backup(conn)
        except sqlite3.Error:
            return replace(report, outcome=UpgradeOutcome.FAILED, reason=reason)
    store.remove_pause(conn, PAUSE_REASON)
    return replace(
        report,
        outcome=UpgradeOutcome.ROLLED_BACK,
        reason=reason,
        restored_db=restored_db,
    )


def _run_locked(
    conn: sqlite3.Connection,
    env: UpgradeEnv,
    report: UpgradeReport,
    recorded_tags: dict[str, object],
    *,
    auto: bool,
    tag: str | None,
    dry_run: bool,
) -> UpgradeReport:
    fetch = _git(env.hub, "fetch", "origin", "main", "refs/tags/v*:refs/tags/v*")
    if fetch.returncode != 0:
        if "would clobber existing tag" in fetch.stderr:
            return replace(
                report, outcome=UpgradeOutcome.REFUSED, reason="tag_mismatch"
            )
        return replace(report, outcome=UpgradeOutcome.BUSY, reason="fetch_failed")
    listed = _git(env.hub, "tag", "--list", "v*")
    if listed.returncode != 0:
        return replace(report, outcome=UpgradeOutcome.BUSY, reason="fetch_failed")
    tags = listed.stdout.splitlines()
    if tag is None:
        tag = candidate(tags, report.previous)
        if tag is None:
            return report
        if auto and _skip_tag(recorded_tags.get(tag), env.now):
            return replace(report, skipped_tag=tag)
    else:
        if tag not in tags:
            return replace(
                report, outcome=UpgradeOutcome.REFUSED, reason="no_tag", tag=tag
            )
        if parse_tag(tag) <= parse_tag(f"v{report.previous}"):
            return replace(
                report, outcome=UpgradeOutcome.REFUSED, reason="not_newer", tag=tag
            )

    report = replace(report, tag=tag)
    try:
        refusal = _refusal_reason(env, tag)
    except github.GitHubError:
        return replace(report, outcome=UpgradeOutcome.BUSY, reason="release_lookup")
    if refusal is not None:
        return replace(report, outcome=UpgradeOutcome.REFUSED, reason=refusal)

    if not dry_run:
        store.add_pause(conn, PAUSE_REASON, since=env.now().isoformat())
    busy = _busy_reason(conn, env.rota_home)
    if busy is not None:
        if not dry_run:
            pause = next(p for p in store.list_pauses(conn) if p.reason == PAUSE_REASON)
            if env.now() - datetime.fromisoformat(pause.since) >= BUSY_TIMEOUT:
                store.remove_pause(conn, PAUSE_REASON)
                busy = "busy_timeout"
        return replace(report, outcome=UpgradeOutcome.BUSY, reason=busy)
    if dry_run:
        return replace(report, outcome=UpgradeOutcome.READY)
    return _install_and_check(conn, env, report, tag)


def _resume_report(
    conn: sqlite3.Connection,
    env: UpgradeEnv,
    report: UpgradeReport,
    *,
    installed_at: str | None,
) -> UpgradeReport:
    install_time = _aware_timestamp(installed_at)
    stuck = ()
    with suppress(Exception):
        stuck = check_stuck(conn, env)
    resumed, stale = resume_sessions(conn, env, installed_at=install_time)
    return replace(report, resumed=resumed, stale=stale, stuck=stuck)


def run_resume_only(
    conn: sqlite3.Connection, env: UpgradeEnv, *, enabled: bool
) -> UpgradeReport:
    """Confirm earlier resumes and resume due main sessions, without upgrading."""
    report = UpgradeReport(
        outcome=UpgradeOutcome.NONE,
        previous=env.installed_version,
        started_at=env.now().isoformat(),
    )
    if not enabled:
        return replace(report, outcome=UpgradeOutcome.DISABLED)

    with (env.rota_home / "upgrade.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return replace(report, outcome=UpgradeOutcome.BUSY, reason="locked")

        installed_at, _ = _read_record(env.rota_home / "upgrade.json")
        return _resume_report(conn, env, report, installed_at=installed_at)


def _restart_agent(env: UpgradeEnv, argv: list[str]) -> str:
    """Stop a long-running agent once so that launchd starts the new code."""
    try:
        result = env.run(argv, timeout=30)
    except OSError, subprocess.SubprocessError:
        return "failed"
    return service.workspace_restart_status(result.returncode)


def run_upgrade(
    conn: sqlite3.Connection,
    env: UpgradeEnv,
    *,
    auto: bool,
    enabled: bool,
    tag: str | None,
    dry_run: bool,
) -> UpgradeReport:
    """Check, install and verify a new tag, rolling back on a failed check."""
    if tag is not None:
        parse_tag(tag)
    report = UpgradeReport(
        outcome=UpgradeOutcome.NONE,
        previous=env.installed_version,
        started_at=env.now().isoformat(),
    )
    if auto and not enabled:
        return replace(report, outcome=UpgradeOutcome.DISABLED)
    try:
        parse_tag(f"v{env.installed_version}")
    except ValueError:
        return replace(report, outcome=UpgradeOutcome.FAILED, reason="bad_version")
    if env.uv is None:
        return replace(report, outcome=UpgradeOutcome.FAILED, reason="uv_missing")
    if env.rota is None:
        return replace(report, outcome=UpgradeOutcome.FAILED, reason="rota_missing")

    with (env.rota_home / "upgrade.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return replace(report, outcome=UpgradeOutcome.BUSY, reason="locked")

        path = env.rota_home / "upgrade.json"
        installed_at, tags = _read_record(path)
        report = _run_locked(
            conn, env, report, tags, auto=auto, tag=tag, dry_run=dry_run
        )
        if dry_run:
            return report
        outcome, reason = report.outcome, report.reason
        if outcome == UpgradeOutcome.INSTALLED:
            installed_at = env.now().isoformat()
        elif (
            outcome
            in (
                UpgradeOutcome.REFUSED,
                UpgradeOutcome.ROLLED_BACK,
                UpgradeOutcome.FAILED,
            )
            or reason == "busy_timeout"
        ):
            if report.tag is not None and reason not in ("no_tag", "not_newer"):
                tags[report.tag] = {
                    "outcome": "busy_timeout"
                    if reason == "busy_timeout"
                    else outcome.value,
                    "reason": reason,
                    "at": env.now().isoformat(),
                }

        if (
            outcome in (UpgradeOutcome.INSTALLED, UpgradeOutcome.ROLLED_BACK)
            and env.uid is not None
        ):
            # The relay first: the workspace server talks to it.
            relay = _restart_agent(env, service.relay_kill_argv(env.uid))
            server = _restart_agent(env, service.workspace_kill_argv(env.uid))
            report = replace(report, relay_restart=relay, workspace_restart=server)

        if outcome in (UpgradeOutcome.NONE, UpgradeOutcome.INSTALLED) or (
            outcome == UpgradeOutcome.BUSY
            and reason in ("tasks", "locks", "busy_timeout")
        ):
            report = replace(report, hub_updated=_fast_forward(env.hub))
            report = _resume_report(conn, env, report, installed_at=installed_at)
        _write_record(path, report, installed_at, tags)
        return report
