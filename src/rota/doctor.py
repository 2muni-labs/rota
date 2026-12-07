"""Periodic health checks, dispatch pauses and stuck task kills."""

import json
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from rota import (
    config,
    gc,
    latest,
    lifecycle,
    notify,
    selfcheck,
    selfcheck_codex,
    service,
    store,
    tracking,
    tracksync,
)
from rota.config import Config, Target
from rota.gc import GcReport
from rota.lifecycle import KillReport
from rota.models import CheckLevel, DoctorCheck, FailureReason, TaskState
from rota.terminal import MainPaneStatus, TmuxTerminal

DEFAULT_DISK_WARN_GB: Final = 10
DEFAULT_DISK_FAIL_GB: Final = 2
TAILSCALE: Final = "/usr/local/bin/tailscale"
STUCK_MARGIN_SEC: Final = 600
EXPIRY_WARN_DAYS: Final = 7
PAUSE_ITEMS: Final = {
    "claude_auth": "claude_auth",
    "codex_auth": "codex_auth",
    "disk": "disk",
    "agent_versions": "agent_unverified",
}
TRACK_STALE_SEC: Final = 3600


@dataclass(frozen=True, slots=True, kw_only=True)
class DoctorReport:
    """What one pass found and did."""

    checks: tuple[DoctorCheck, ...] = ()
    killed: tuple[str, ...] = ()
    paused: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    gc: GcReport | None = None


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def run_doctor(
    conn: sqlite3.Connection,
    *,
    settings: Config,
    targets: Mapping[str, Target],
    rota_home: Path,
    home: Path,
    now: datetime,
    environ: Mapping[str, str],
    disk_warn_gb: int = DEFAULT_DISK_WARN_GB,
    disk_fail_gb: int = DEFAULT_DISK_FAIL_GB,
    run: service.Runner = service.run_command,
    free_bytes: Callable[[Path], int] = _free_bytes,
    terminal: service.TerminalFactory = TmuxTerminal,
    send: Callable[..., notify.Outcome] = notify.send,
    collect: Callable[..., GcReport] = gc.collect,
    kill: Callable[..., KillReport] = lifecycle.kill_task,
    check_current: Callable[
        ..., selfcheck.CurrentCheck
    ] = selfcheck.check_current_claude,
    check_current_codex: Callable[
        ..., selfcheck.CurrentCheck
    ] = selfcheck_codex.check_current_codex,
    hub: Path | None = None,
    check_latest: Callable[..., tuple[CheckLevel, str | None]] = latest.check,
) -> DoctorReport:
    """Check health independently, pause dispatch as needed and kill stuck runs."""
    checks: list[DoctorCheck] = []
    killed: list[str] = []
    errors: list[str] = []
    gc_report: GcReport | None = None
    at = now.isoformat()
    severity = {CheckLevel.OK: 0, CheckLevel.WARN: 1, CheckLevel.FAIL: 2}

    def inspect_item(item: str, target: str) -> tuple[CheckLevel, str | None] | None:
        nonlocal gc_report
        if item == "main_session":
            record = rota_home / target / "terminal.json"
            if not record.exists():
                return None
            main_path = (
                settings.codex_path
                if settings.main_agent == "codex"
                else settings.claude_path
            )
            if main_path is None:
                return CheckLevel.WARN, "not_configured"
            status = terminal(f"rota-{target}", record).main_pane_status(main_path)
            if status is MainPaneStatus.ALIVE:
                return CheckLevel.OK, None
            return CheckLevel.WARN, status.value

        if item == "track_sync":
            return track_sync_check(conn, target, now=now)

        if item == "agent_latest":
            if hub is None:
                return None
            return check_latest(
                rota_home=rota_home, hub=hub, now=now, skip_claude=settings.skip_claude
            )

        if item == "agent_versions":
            currents: dict[str, selfcheck.CurrentCheck] = {}
            if not settings.skip_claude:
                currents["claude"] = (
                    selfcheck.CurrentCheck("error", "not_configured", None)
                    if settings.claude_path is None
                    else check_current(
                        rota_home=rota_home, claude_path=settings.claude_path
                    )
                )
            currents["codex"] = (
                selfcheck.CurrentCheck("error", "not_configured", None)
                if settings.codex_path is None
                else check_current_codex(
                    rota_home=rota_home, codex_path=settings.codex_path
                )
            )
            details = []
            for agent, current in currents.items():
                if current.status == "ok":
                    continue
                detail = (
                    "no_record"
                    if current.status == "no_record"
                    else f"{current.status}:{current.reason}"
                )
                details.append(f"{agent}={detail}")
            if details:
                return CheckLevel.FAIL, ",".join(details)
            return CheckLevel.OK, None

        if item == "disk":
            result = _disk_check(free_bytes(rota_home), disk_warn_gb, disk_fail_gb)
            if result[0] is not CheckLevel.OK:
                try:
                    gc_report = collect(
                        conn,
                        targets=targets,
                        rota_home=rota_home,
                        now=now,
                        retention_days=settings.retention_days,
                    )
                except Exception as exc:
                    errors.append(f"disk gc {type(exc).__name__}")
                else:
                    result = _disk_check(
                        free_bytes(rota_home), disk_warn_gb, disk_fail_gb
                    )
            return result

        return _command_check(
            item, settings=settings, rota_home=rota_home, now=now, run=run
        )

    def process_item(item: str, target: str = "") -> None:
        try:
            result = inspect_item(item, target)
            if result is None:
                return
            level, detail = result
            checks.append(
                DoctorCheck(target=target, item=item, level=level, detail=detail, at=at)
            )
            previous = next(
                (
                    row.level
                    for row in store.list_doctor_checks(conn)
                    if row.target == target and row.item == item
                ),
                CheckLevel.OK,
            )
            recorded_level = level
            if severity[level] > severity[previous]:
                # Network I/O must finish before taking the database write lock.
                outcome = send(
                    f"doctor_{item}",
                    settings=settings,
                    rota_home=rota_home,
                    home=home,
                    now=now,
                    target=target,
                    level=level.value,
                )
                if outcome in (notify.Outcome.FAILED, notify.Outcome.SUPPRESSED):
                    recorded_level = previous

            with store.transaction(conn):
                store.record_doctor_check(
                    conn,
                    target=target,
                    item=item,
                    level=recorded_level,
                    detail=detail,
                    at=at,
                )
                if item in PAUSE_ITEMS:
                    reason = PAUSE_ITEMS[item]
                    if level is CheckLevel.FAIL:
                        store.add_pause(conn, reason, since=at, note=detail)
                    else:
                        store.remove_pause(conn, reason)
        except Exception as exc:
            label = (
                f"{target}/{item}" if item in ("main_session", "track_sync") else item
            )
            errors.append(f"{label} {type(exc).__name__}")

    for name in sorted(targets):
        process_item("main_session", name)
    for name in sorted(targets):
        process_item("track_sync", name)
    for item in (
        "claude_auth",
        "codex_auth",
        "github_app",
        "disk",
        "network",
        "agent_versions",
        "agent_latest",
    ):
        process_item(item)

    try:
        running_tasks = store.list_tasks(conn, states=[TaskState.RUNNING])
    except Exception as exc:
        errors.append(f"stuck_task {type(exc).__name__}")
        running_tasks = ()

    for task in running_tasks:
        try:
            latest = store.latest_run(conn, task.id)
            if latest is None or latest.started_at is None:
                continue
            elapsed = now - datetime.fromisoformat(latest.started_at)
            if elapsed <= timedelta(seconds=task.timeout_sec + STUCK_MARGIN_SEC):
                continue
            report = kill(
                conn,
                task.id,
                paths=config.target_paths(rota_home, task.target),
                environ=environ,
            )
            if report.failure_reason is FailureReason.ABORTED:
                killed.append(task.id)
                send(
                    "doctor_stuck_task",
                    settings=settings,
                    rota_home=rota_home,
                    home=home,
                    now=now,
                    target=task.target,
                    task_id=task.id,
                    dedup=False,
                )
        except Exception as exc:
            errors.append(f"stuck_task/{task.id} {type(exc).__name__}")

    try:
        paused = tuple(pause.reason for pause in store.list_pauses(conn))
    except Exception as exc:
        errors.append(f"paused {type(exc).__name__}")
        paused = ()

    return DoctorReport(
        checks=tuple(checks),
        killed=tuple(killed),
        paused=paused,
        errors=tuple(errors),
        gc=gc_report,
    )


def track_sync_check(
    conn: sqlite3.Connection, target: str, *, now: datetime
) -> tuple[CheckLevel, str | None] | None:
    """Judge a target's GitHub tracking sync from its last runs."""
    if tracking.repository(conn, target) is None:
        return None
    run = tracking.get_run(conn, target)
    if run is None:
        return CheckLevel.WARN, "never_run"
    if run.consecutive_failures >= tracksync.FAILURE_NOTIFY_AFTER:
        return CheckLevel.WARN, "failing"
    if run.last_success_at is None:
        return CheckLevel.OK, None
    if now - datetime.fromisoformat(run.last_success_at) > timedelta(
        seconds=TRACK_STALE_SEC
    ):
        return CheckLevel.WARN, "stale"
    return CheckLevel.OK, None


def _disk_check(free: int, warn_gb: int, fail_gb: int) -> tuple[CheckLevel, str]:
    if free < fail_gb * 10**9:
        level = CheckLevel.FAIL
    elif free < warn_gb * 10**9:
        level = CheckLevel.WARN
    else:
        level = CheckLevel.OK
    return level, f"free_gb={free // 10**9}"


def _json_object(output: str) -> dict[str, object] | None:
    try:
        value = json.loads(output)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _command_check(
    item: str,
    *,
    settings: Config,
    rota_home: Path,
    now: datetime,
    run: service.Runner,
) -> tuple[CheckLevel, str | None]:
    """Reduce command results to fixed details without retaining private output."""
    failure_level = CheckLevel.FAIL
    if item == "claude_auth":
        if settings.skip_claude:
            return CheckLevel.OK, "skipped:not_configured"
        if settings.claude_path is None:
            return failure_level, "not_configured"
        argv = [str(settings.claude_path), "auth", "status", "--json"]
    elif item == "codex_auth":
        if settings.codex_path is None:
            return failure_level, "not_configured"
        argv = [str(settings.codex_path), "login", "status"]
    elif item == "github_app":
        argv = [str(rota_home / "bin" / "ghapp-token.sh")]
    else:
        failure_level = CheckLevel.WARN
        tailscale = (
            str(settings.tailscale_path)
            if settings.tailscale_path is not None
            else TAILSCALE
        )
        argv = [tailscale, "status", "--json"]

    try:
        result = run(argv)
    except (OSError, subprocess.SubprocessError) as exc:
        return failure_level, type(exc).__name__
    if result.returncode != 0:
        return failure_level, f"exit={result.returncode}"

    if item == "codex_auth":
        return CheckLevel.OK, None
    if item == "github_app":
        if not result.stdout.strip():
            return failure_level, "empty"
        return CheckLevel.OK, None

    data = _json_object(result.stdout)
    if data is None:
        return failure_level, "not_json"
    if item == "claude_auth":
        if data.get("loggedIn") is not True:
            return failure_level, "not_logged_in"
        expiry = data.get("loginExpiresAt")
        if expiry is not None:
            if not isinstance(expiry, str):
                return CheckLevel.WARN, "expiry_unreadable"
            try:
                expires_at = datetime.fromisoformat(expiry)
            except ValueError:
                return CheckLevel.WARN, "expiry_unreadable"
            if expires_at.utcoffset() is None:
                return CheckLevel.WARN, "expiry_unreadable"
            if expires_at - now <= timedelta(days=EXPIRY_WARN_DAYS):
                return CheckLevel.WARN, "expires_soon"
    else:
        self_info = data.get("Self")
        if (
            data.get("BackendState") != "Running"
            or not isinstance(self_info, dict)
            or self_info.get("Online") is not True
        ):
            return failure_level, "not_running"
    return CheckLevel.OK, None
