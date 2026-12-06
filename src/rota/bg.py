"""Run rota commands in the background and queue a notice when they end (5.6)."""

import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

ALLOWED: Final = ("run", "wait", "review", "explore")


class BgNotAllowedError(ValueError):
    """rota bg runs only rota run, wait, review and explore."""


def validate(argv: Sequence[str]) -> None:
    raise NotImplementedError


def bg_dir(rota_home: Path, target: str) -> Path:
    raise NotImplementedError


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


def worker_main(argv: Sequence[str]) -> int:
    raise NotImplementedError
