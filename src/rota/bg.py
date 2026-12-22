"""Run rota commands in the background and deliver completion notices (5.6)."""

import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Final

from rota import config

ALLOWED: Final = ("run", "wait", "review", "explore")
WORKER_CODE: Final = (
    "import sys; from rota import bg; sys.exit(bg.worker_main(sys.argv[1:]))"
)
CHILD_CODE: Final = "import sys; from rota import cli; sys.exit(cli.main(sys.argv[1:]))"
QUEUE_TIMEOUT_SEC: Final = 60
TOKEN_NAMES: Final = ("GH_TOKEN", "GITHUB_TOKEN")


class BgNotAllowedError(ValueError):
    """rota bg runs only rota run, wait, review and explore."""


def validate(argv: Sequence[str]) -> None:
    raise NotImplementedError


def bg_dir(rota_home: Path, target: str) -> Path:
    return config.target_paths(rota_home, target).root / "bg"


def _mkdir_private(directory: Path) -> None:
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        _mkdir_private(directory.parent)
        directory.mkdir(mode=0o700, exist_ok=True)


def allocate(directory: Path) -> tuple[int, Path]:
    raise NotImplementedError


def notice_text(bg_id: int, argv: Sequence[str], out_path: Path) -> str:
    raise NotImplementedError


def launch(
    argv: Sequence[str],
    *,
    target: str,
    rota_home: Path,
    environ: Mapping[str, str],
    popen: Callable[..., object] = subprocess.Popen,
) -> tuple[int, Path]:
    raise NotImplementedError


def _now() -> datetime:
    return datetime.now(UTC)


def run_worker(
    target: str,
    bg_id: int,
    out_path: Path,
    args: Sequence[str],
    *,
    rota_home: Path,
    environ: Mapping[str, str],
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
    now: Callable[[], datetime] = _now,
) -> int:
    raise NotImplementedError


def deliver(
    target: str,
    *,
    rota_home: Path,
    environ: Mapping[str, str] | None = None,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
    now: Callable[[], datetime] = _now,
) -> tuple[int, ...]:
    """Queue the target's undelivered notices into its Codex main (ADR 0060 D9).

    codex queue starts a turn when the session is idle and runs after the current
    turn otherwise. Notices stay undelivered unless it exits 0.
    """
    raise NotImplementedError


KST: Final = timezone(timedelta(hours=9))


def kst_date(now: datetime) -> str:
    """Return the Korean calendar date of now."""
    raise NotImplementedError


def daily_notice_text(date: str) -> str:
    """Return the daily report request notice of a date."""
    raise NotImplementedError


def queue_daily(
    rota_home: Path, *, targets: Sequence[str], main_agent: str, now: datetime
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Queue the daily report request once per target for a Codex main."""
    raise NotImplementedError


def worker_main(argv: Sequence[str]) -> int:
    raise NotImplementedError
