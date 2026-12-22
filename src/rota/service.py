"""launchd agents: install, uninstall and restore of missing main sessions."""

import os
import plistlib
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from rota.terminal import SessionProbe, TmuxTerminal

LABELS: Final = (
    "rota.session",
    "rota.doctor",
    "rota.gc",
    "rota.track",
    "rota.fulltest",
    "rota.upgrade",
    "rota.resume",
    "rota.daily",
    "rota.relay",
    "rota.workspace",
)
RELAY_LABEL: Final = "rota.relay"
WORKSPACE_LABEL: Final = "rota.workspace"
LAUNCHCTL: Final = "/bin/launchctl"
PLUTIL: Final = "/usr/bin/plutil"

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
TerminalFactory = Callable[[str, Path], TmuxTerminal]


@dataclass(frozen=True, slots=True, kw_only=True)
class ServiceReport:
    """Labels handled by install or uninstall. ok is true when nothing failed."""

    ok: bool
    done: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class RestoreReport:
    """What one restore pass did for each target that has a terminal record."""

    opened: tuple[str, ...] = ()
    already_open: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


def run_command(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv), capture_output=True, text=True, check=False, timeout=30
    )


def agent_path(*, rota: Path, tmux: Path, uv: Path | None = None) -> str:
    directories = [str(rota.parent), str(tmux.parent)]
    if uv is not None:
        directories.append(str(uv.parent))
    directories.extend(("/usr/bin", "/bin", "/usr/sbin", "/sbin"))
    return ":".join(dict.fromkeys(directories))


def agent_plist(
    label: str,
    *,
    rota: Path,
    tmux: Path,
    hub: Path,
    rota_home: Path,
    uv: Path | None = None,
    custom_rota_home: bool = False,
) -> dict[str, object]:
    match label:
        case "rota.session":
            arguments = [str(rota), "service", "restore"]
            schedule = {"RunAtLoad": True, "AbandonProcessGroup": True}
        case "rota.doctor":
            arguments = [str(rota), "doctor"]
            schedule = {"StartInterval": 600}
        case "rota.gc":
            arguments = [str(rota), "gc"]
            schedule = {"StartCalendarInterval": {"Hour": 4, "Minute": 0}}
        case "rota.track":
            arguments = [str(rota), "track", "sync", "--all"]
            schedule = {"StartInterval": 600}
        case "rota.fulltest":
            arguments = [str(rota), "fulltest", "--all"]
            schedule = {"StartCalendarInterval": {"Hour": 3, "Minute": 0}}
        case "rota.upgrade":
            arguments = [str(rota), "upgrade", "--auto"]
            schedule = {"StartInterval": 600}
        case "rota.resume":
            arguments = [str(rota), "upgrade", "--resume-only"]
            schedule = {"StartInterval": 60}
            uv = None
        case "rota.daily":
            arguments = [str(rota), "daily"]
            schedule = {"StartCalendarInterval": {"Hour": 8, "Minute": 57}}
        case "rota.relay":
            arguments = [str(rota), "relay", "serve"]
            schedule = {"RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}}
            uv = None
        case "rota.workspace":
            arguments = [str(rota), "workspace", "serve"]
            schedule = {"RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}}
            uv = None
        case _:
            raise ValueError(f"Unknown agent label: {label}")
    environment = {
        "ROTA_HUB": str(hub),
        "PATH": agent_path(rota=rota, tmux=tmux, uv=uv),
    }
    if custom_rota_home:
        environment["ROTA_HOME"] = str(rota_home)
    log = str(rota_home / "service" / f"{label}.log")
    return {
        "Label": label,
        "ProgramArguments": arguments,
        "EnvironmentVariables": environment,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        **schedule,
    }


def _command_failure(
    argv: Sequence[str], *, run: Runner, accepted: tuple[int, ...] = (0,)
) -> str | None:
    """Describe a command failure without including its output or exception text."""
    try:
        result = run(argv)
    except (OSError, subprocess.SubprocessError) as exc:
        return type(exc).__name__
    if result.returncode not in accepted:
        return f"exit={result.returncode}"
    return None


def _write_plist(path: Path, value: dict[str, object]) -> None:
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = stream.name
            plistlib.dump(value, stream)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def install(
    *,
    rota: Path,
    tmux: Path,
    hub: Path,
    home: Path,
    rota_home: Path,
    uid: int,
    uv: Path | None = None,
    custom_rota_home: bool = False,
    workspace: bool = False,
    run: Runner = run_command,
) -> ServiceReport:
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    (rota_home / "service").mkdir(parents=True, exist_ok=True)
    done: list[str] = []
    skipped: list[str] = []
    for label in LABELS:
        failure = _command_failure(
            [LAUNCHCTL, "bootout", f"gui/{uid}/{label}"], run=run, accepted=(0, 3)
        )
        if failure is not None:
            return ServiceReport(
                ok=False,
                done=tuple(done),
                skipped=tuple(skipped),
                failed=(f"{label} bootout {failure}",),
            )
        path = agents / f"{label}.plist"
        if label in (RELAY_LABEL, WORKSPACE_LABEL) and not workspace:
            path.unlink(missing_ok=True)
            skipped.append(label)
            continue
        _write_plist(
            path,
            agent_plist(
                label,
                rota=rota,
                tmux=tmux,
                hub=hub,
                rota_home=rota_home,
                uv=uv,
                custom_rota_home=custom_rota_home,
            ),
        )
        failure = _command_failure([PLUTIL, "-lint", str(path)], run=run)
        if failure is not None:
            path.unlink(missing_ok=True)
            return ServiceReport(
                ok=False,
                done=tuple(done),
                skipped=tuple(skipped),
                failed=(f"{label} lint {failure}",),
            )
        failure = _command_failure(
            [LAUNCHCTL, "bootstrap", f"gui/{uid}", str(path)], run=run
        )
        if failure is not None:
            return ServiceReport(
                ok=False,
                done=tuple(done),
                skipped=tuple(skipped),
                failed=(f"{label} bootstrap {failure}",),
            )
        done.append(label)
    return ServiceReport(ok=True, done=tuple(done), skipped=tuple(skipped))


def workspace_kill_argv(uid: int) -> list[str]:
    """The launchctl command that stops the workspace agent so KeepAlive restarts it."""
    return [LAUNCHCTL, "kill", "TERM", f"gui/{uid}/{WORKSPACE_LABEL}"]


def workspace_restart_status(returncode: int) -> str:
    """Classify the exit code of workspace_kill_argv without keeping any output."""
    if returncode == 0:
        return "restarted"
    if returncode == 113:
        return "not_loaded"
    return "failed"


def restart_agent(
    argv: Sequence[str],
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_command,
    timeout: float | None = None,
) -> str:
    """Stop a launchd agent with TERM so that KeepAlive starts it again."""
    try:
        if timeout is None:
            result = run(argv)
        else:
            result = run(argv, timeout=timeout)
    except OSError, subprocess.SubprocessError:
        return "failed"
    # launchctl kill answers the same way for every label.
    return workspace_restart_status(result.returncode)


def restart_workspace(*, uid: int, run: Runner = run_command) -> str:
    """Stop the workspace server so that launchd starts it again (KeepAlive)."""
    return restart_agent(workspace_kill_argv(uid), run=run)


def relay_kill_argv(uid: int) -> list[str]:
    """The launchctl command that stops the relay agent so KeepAlive restarts it."""
    return [LAUNCHCTL, "kill", "TERM", f"gui/{uid}/{RELAY_LABEL}"]


def restart_relay(*, uid: int, run: Runner = run_command) -> str:
    """Stop the contract relay so that launchd starts it again (KeepAlive)."""
    return restart_agent(relay_kill_argv(uid), run=run)


def uninstall(*, home: Path, uid: int, run: Runner = run_command) -> ServiceReport:
    agents = home / "Library" / "LaunchAgents"
    done: list[str] = []
    failed: list[str] = []
    for label in LABELS:
        failure = _command_failure(
            [LAUNCHCTL, "bootout", f"gui/{uid}/{label}"], run=run, accepted=(0, 3)
        )
        if failure is not None:
            failed.append(f"{label} bootout {failure}")
            continue
        (agents / f"{label}.plist").unlink(missing_ok=True)
        done.append(label)
    return ServiceReport(ok=not failed, done=tuple(done), failed=tuple(failed))


def restore(
    targets: Iterable[str],
    *,
    rota: Path,
    rota_home: Path,
    run: Runner = run_command,
    terminal: TerminalFactory = TmuxTerminal.from_record,
) -> RestoreReport:
    opened: list[str] = []
    already_open: list[str] = []
    failed: list[str] = []
    for target in sorted(targets):
        record = rota_home / target / "terminal.json"
        if not record.exists():
            continue
        probe = terminal(f"rota-{target}", record).probe_session()
        if probe is SessionProbe.PRESENT:
            already_open.append(target)
        elif probe is SessionProbe.UNAVAILABLE:
            failed.append(f"{target} unavailable")
        elif probe is SessionProbe.ABSENT:
            failure = _command_failure(
                [str(rota), "open", target, "--no-attach"], run=run
            )
            if failure is None:
                opened.append(target)
            else:
                failed.append(f"{target} open {failure}")
    return RestoreReport(
        opened=tuple(opened), already_open=tuple(already_open), failed=tuple(failed)
    )
