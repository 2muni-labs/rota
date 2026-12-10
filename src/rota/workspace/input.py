"""Terminal input: permission, the host lock, audit, ownership and seq (m-ws-input).

Security design chapter 4 and technical design 4.15 define the behaviour. One
InstanceInput judges the input of one session instance and is its
terminal.Access. The host input lock is one file; the audit log is one JSON
line per input, never its bytes. Connections, messages and the PTY writer are
wired by m-ws-wire.
"""

import os  # noqa: F401 - used by the implementation
import time
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

LOCK_NAME = "input-lock.json"
AUDIT_DIR = "audit"
MAX_INPUT = 65_536
MAX_SIZE = 1000


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _utc_now() -> datetime:
    return datetime.now(UTC)


class BadInput(ValueError):
    """A term_input or term_resize message that is not well formed."""


class InputLock:
    """The host input lock: locked while its file exists."""

    def __init__(self, path: Path) -> None:
        raise NotImplementedError

    def locked(self) -> bool:
        raise NotImplementedError


def lock(path: Path, *, now_iso: Callable[[], str] = _now_iso) -> None:
    raise NotImplementedError


def unlock(path: Path) -> None:
    raise NotImplementedError


class AuditLog:
    """One JSON line per input in a daily file; never the input bytes."""

    def __init__(
        self, directory: Path, *, now: Callable[[], datetime] = _utc_now
    ) -> None:
        raise NotImplementedError

    @property
    def failed(self) -> bool:
        raise NotImplementedError

    def record(self, entry: Mapping[str, object]) -> None:
        raise NotImplementedError


@dataclass(frozen=True)
class Conn:
    """What input needs to know of one connection."""

    key: Hashable
    conn_gen: int
    device_id: str
    device: str
    permission: Literal["view", "input"]


class InstanceInput:
    """Ownership and input of one session instance; a terminal.Access."""

    def __init__(
        self,
        instance: str,
        window_id: str,
        *,
        lock: InputLock,
        audit: AuditLog,
        write: Callable[[bytes], int],
        resize: Callable[[int, int], None],
    ) -> None:
        raise NotImplementedError

    @property
    def owner_gen(self) -> int:
        raise NotImplementedError

    def attach(self, conn: Conn) -> None:
        raise NotImplementedError

    def detach(self, key: Hashable) -> bool:
        raise NotImplementedError

    def set_permission(self, key: Hashable, permission: str) -> bool:
        raise NotImplementedError

    def end(self) -> None:
        raise NotImplementedError

    def owner(self, key: Hashable) -> dict[str, object]:
        raise NotImplementedError

    def input_reason(self, key: Hashable) -> str | None:
        raise NotImplementedError

    def take(self, key: Hashable) -> bool:
        raise NotImplementedError

    def submit_input(
        self,
        key: Hashable,
        message: Mapping[str, object],
        state: Mapping[str, object],
    ) -> dict[str, object]:
        raise NotImplementedError

    def submit_resize(
        self,
        key: Hashable,
        message: Mapping[str, object],
        state: Mapping[str, object],
    ) -> dict[str, object]:
        raise NotImplementedError


__all__ = [
    "AUDIT_DIR",
    "LOCK_NAME",
    "MAX_INPUT",
    "MAX_SIZE",
    "AuditLog",
    "BadInput",
    "Conn",
    "InputLock",
    "InstanceInput",
    "lock",
    "unlock",
]
