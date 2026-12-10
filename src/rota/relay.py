"""Contract relay: keep output contract data and send changes to subscribers.

The workspace server cannot read state.db inside its sandbox profile, so this
pipeline-side process reads it and serves snapshots and updates over one Unix
socket (ADR 0057, technical design 4.15 "계약 중계기").
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

PROTOCOL: Final = 1
KINDS: Final = ("status", "show", "events", "doctor_checks", "roadmap", "versions")
CONTRACTS: Final = {
    "status": 1,
    "show": 1,
    "events": 2,
    "doctor_checks": 1,
    "roadmap": 1,
    "versions": 2,
}
MAX_LINE: Final = 1 << 20
RING: Final = 256
EVENT_KEEP: Final = 256
QUEUE_LIMIT: Final = 64
WRITE_TIMEOUT: Final = 10.0
PING_TIMEOUT: Final = 30.0
DB_POLL: Final = 0.2
FILE_POLL: Final = 5.0
SOCKET_NAME: Final = "relay.sock"
GENERATION_FILE: Final = "generation"


class RelayError(Exception):
    """The relay cannot start: a bad directory, socket path or database."""


def relay_dir(rota_home: Path) -> Path:
    """Return the relay's directory under the rota home."""
    raise NotImplementedError


def prepare_dir(directory: Path) -> Path:
    """Make the directory 0700, clear a stale socket and return the socket path."""
    raise NotImplementedError


def next_generation(directory: Path, *, now: Callable[[], float] = time.time) -> int:
    """Return and record a generation larger than the last one."""
    raise NotImplementedError


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open state.db read-only and refuse a schema this rota does not know."""
    raise NotImplementedError


def wrap(kind: str, body: Mapping[str, object]) -> dict[str, object]:
    """Wrap a body as the CLI prints that contract command."""
    raise NotImplementedError


def status_body(conn: sqlite3.Connection, *, now: datetime) -> dict[str, object]:
    """Return the rota status body for every target."""
    raise NotImplementedError


def doctor_checks_body(conn: sqlite3.Connection, *, now: datetime) -> dict[str, object]:
    """Return the stored doctor checks with last_at and stale."""
    raise NotImplementedError


class Relay:
    """Contract data, its generation and sequence, and recent updates."""

    generation: int
    seq: int

    def __init__(
        self, generation: int, *, ring: int = RING, event_keep: int = EVENT_KEEP
    ) -> None:
        raise NotImplementedError

    def put(
        self,
        kind: str,
        key: str | None,
        data: Mapping[str, object] | None,
        *,
        source_at: str,
    ) -> dict[str, object] | None:
        raise NotImplementedError

    def add_events(
        self, rows: Sequence[Mapping[str, object]], *, source_at: str
    ) -> dict[str, object] | None:
        raise NotImplementedError

    def snapshot(self, kinds: Collection[str]) -> list[dict[str, object]]:
        raise NotImplementedError

    def resume(
        self, kinds: Collection[str], generation: int, seq: int
    ) -> list[dict[str, object]]:
        raise NotImplementedError


class Outbox:
    """One connection's send queue, merging updates of the same item."""

    def __init__(self, limit: int = QUEUE_LIMIT) -> None:
        raise NotImplementedError

    def push(self, message: Mapping[str, object]) -> bool:
        raise NotImplementedError

    def take(self) -> list[dict[str, object]]:
        raise NotImplementedError

    def __len__(self) -> int:
        raise NotImplementedError


class Watcher:
    """Rebuild contract data when state.db or the version files change."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        relay: Relay,
        *,
        rota_home: Path,
        targets: Sequence[str],
        roadmap: Callable[[sqlite3.Connection, str], Mapping[str, object]],
        versions: Callable[[], Mapping[str, object]],
        version_files: Sequence[Path],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        raise NotImplementedError

    def prime(self) -> list[dict[str, object]]:
        raise NotImplementedError

    def poll_db(self) -> list[dict[str, object]]:
        raise NotImplementedError

    def poll_files(self) -> list[dict[str, object]]:
        raise NotImplementedError


class RelayServer:
    """Serve hello, subscribe and ping, and send each connection its updates."""

    def __init__(
        self,
        relay: Relay,
        *,
        write_timeout: float = WRITE_TIMEOUT,
        ping_timeout: float = PING_TIMEOUT,
        max_line: int = MAX_LINE,
        queue_limit: int = QUEUE_LIMIT,
    ) -> None:
        raise NotImplementedError

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        raise NotImplementedError

    def publish(self, messages: Sequence[Mapping[str, object]]) -> None:
        raise NotImplementedError


async def run(
    directory: Path,
    server: RelayServer,
    watcher: Watcher,
    *,
    db_poll: float = DB_POLL,
    file_poll: float = FILE_POLL,
    stop: asyncio.Event | None = None,
) -> None:
    """Serve the socket and publish what the watcher finds until stop is set."""
    raise NotImplementedError
