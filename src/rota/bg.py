"""Run rota commands in the background and deliver completion notices (5.6)."""

import fcntl
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Final

from rota import config, launcher, store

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
    if len(argv) < 2 or argv[0] != "rota" or argv[1] not in ALLOWED:
        raise BgNotAllowedError(
            "rota bg는 rota run, wait, review, explore만 실행합니다."
        )


def bg_dir(rota_home: Path, target: str) -> Path:
    return config.target_paths(rota_home, target).root / "bg"


def _mkdir_private(directory: Path) -> None:
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        _mkdir_private(directory.parent)
        directory.mkdir(mode=0o700, exist_ok=True)


def allocate(directory: Path) -> tuple[int, Path]:
    _mkdir_private(directory)
    highest = max(
        (
            int(path.stem)
            for path in directory.glob("*.out")
            if path.stem.isascii() and path.stem.isdecimal()
        ),
        default=0,
    )
    bg_id = highest + 1
    while True:
        out_path = directory / f"{bg_id}.out"
        try:
            descriptor = os.open(out_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            bg_id += 1
            continue
        os.close(descriptor)
        return bg_id, out_path


def notice_text(bg_id: int, argv: Sequence[str], out_path: Path) -> str:
    subject = next((arg for arg in argv[2:] if not arg.startswith("-")), "-")
    return f"[rota-notice] bg {bg_id} {argv[1]} {subject} 종료, 출력: {out_path}"


def launch(
    argv: Sequence[str],
    *,
    target: str,
    rota_home: Path,
    environ: Mapping[str, str],
    popen: Callable[..., object] = subprocess.Popen,
) -> tuple[int, Path]:
    validate(argv)
    bg_id, out_path = allocate(bg_dir(rota_home, target))
    popen(
        [
            sys.executable,
            "-c",
            WORKER_CODE,
            target,
            str(bg_id),
            str(out_path),
            *argv[1:],
        ],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        env=dict(environ),
    )
    return bg_id, out_path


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
    with out_path.open("ab") as output:
        try:
            completed = run(
                [sys.executable, "-c", CHILD_CODE, *args],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                env=dict(environ),
            )
        except OSError:
            exit_code = 127
        else:
            exit_code = completed.returncode

    with closing(store.connect(config.state_db_path(rota_home))) as conn:
        store.insert_notice(
            conn,
            target=target,
            text=notice_text(bg_id, ["rota", *args], out_path),
            bg_id=bg_id,
            exit_code=exit_code,
            out_path=str(out_path),
            created_at=now().isoformat(),
        )
    with suppress(Exception):
        deliver(target, rota_home=rota_home)
    return exit_code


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
    settings = config.load_config(rota_home)
    if settings.main_agent != "codex" or settings.codex_path is None:
        return ()
    directory = bg_dir(rota_home, target)
    _mkdir_private(directory)
    lock = os.open(directory / "deliver.lock", os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(store.connect(config.state_db_path(rota_home))) as conn:
            session_id = store.main_session_id(conn, target=target)
            notices = store.pending_notices(conn, target=target)
            if session_id is None or not notices:
                return ()
            env = dict(os.environ if environ is None else environ)
            for name in TOKEN_NAMES:
                env.pop(name, None)
            env["CODEX_HOME"] = str(rota_home / launcher.CODEX_HOME_NAME)
            try:
                completed = run(
                    [
                        str(settings.codex_path),
                        "queue",
                        "--thread",
                        session_id,
                        "--message",
                        "\n".join(notice.text for notice in notices),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    timeout=QUEUE_TIMEOUT_SEC,
                )
            except OSError, subprocess.SubprocessError:
                return ()
            if completed.returncode != 0:
                return ()
            ids = tuple(notice.id for notice in notices)
            store.mark_delivered(conn, ids=ids, at=now().isoformat())
            return ids
    finally:
        os.close(lock)


KST: Final = timezone(timedelta(hours=9))


def kst_date(now: datetime) -> str:
    """Return the Korean calendar date of now."""
    return now.astimezone(KST).date().isoformat()


def daily_notice_text(date: str) -> str:
    """Return the daily report request notice of a date."""
    return (
        f"[rota-notice] daily {date}: "
        "docs/daily/plan-report.md대로 일일 보고와 계획 초안을 쓰세요"
    )


def queue_daily(
    rota_home: Path, *, targets: Sequence[str], main_agent: str, now: datetime
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Queue the daily report request once per target for a Codex main."""
    if main_agent != "codex":
        return (), ()

    text = daily_notice_text(kst_date(now))
    created_at = now.isoformat()
    queued: list[str] = []
    existing: list[str] = []
    with (
        closing(store.connect(config.state_db_path(rota_home))) as conn,
        store.transaction(conn),
    ):
        for target in sorted(targets):
            notice_id = store.insert_daily_notice(
                conn, target=target, text=text, created_at=created_at
            )
            if notice_id is None:
                existing.append(target)
            else:
                queued.append(target)

    for target in queued:
        with suppress(Exception):
            deliver(target, rota_home=rota_home)
    return tuple(queued), tuple(existing)


def worker_main(argv: Sequence[str]) -> int:
    target, bg_id, out_path, *args = argv
    return run_worker(
        target,
        int(bg_id),
        Path(out_path),
        args,
        rota_home=config.rota_home(os.environ),
        environ=os.environ,
    )
