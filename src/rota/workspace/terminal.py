"""One terminal session instance: output generations, cursors and the pty source.

The workspace server attaches one tmux client (a pty) per session instance and
shares its output among connections (m-ws-terminal, technical design 4.15).
Session is sans-IO: every method returns what to send as a list of Send.
PtySource reads the tmux client; PaneTerminal ties tmux, the session and the
source together. Ownership, input and message parsing live elsewhere
(m-ws-input, m-ws-wire).
"""

import asyncio
import fcntl
import os
import struct
import subprocess
import termios
import time
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from rota.workspace.tmux import PaneIdentity, Tmux

RETAIN = 1_048_576
WINDOW = 131_072
MAX_PAYLOAD = 65_536
MAX_HEADER = 4096
MAX_SUBSCRIBERS = 16
MAX_SESSIONS = 32
REGEN_INTERVAL = 1.0
READ_CHUNK = 65_536
BATCH_MAX = 262_144
CLOSE_WAIT = 2.0
TERM = "xterm-256color"
# No in-stream signal proves a redraw finished (Codex X8, 2026-12-10). Until
# acceptance evidence exists, input stays closed on every parser that began
# with a seed (technical design 4.15).
SEED_INPUT_ACCEPTED = False


class SessionFull(Exception):
    """The session already has MAX_SUBSCRIBERS subscribers."""


class FrameError(ValueError):
    """A binary output frame or its header is not valid."""


@dataclass(frozen=True)
class Send:
    """One item for one connection: a JSON message (dict) or an output frame."""

    key: Hashable
    item: dict[str, object] | bytes


class Access(Protocol):
    """Ownership and input permission of a connection (m-ws-input)."""

    def owner(self, key: Hashable) -> dict[str, object]: ...

    def input_reason(self, key: Hashable) -> str | None: ...


class ViewOnly:
    """The default access: nobody owns the instance and every connection only views."""

    def owner(self, key: Hashable) -> dict[str, object]:
        return {"owner_gen": 0, "holder": "none"}

    def input_reason(self, key: Hashable) -> str | None:
        return "view_only"


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def set_winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def instance_id(identity: PaneIdentity) -> str:
    raise NotImplementedError


def encode_frame(instance: str, out_gen: int, offset: int, payload: bytes) -> bytes:
    raise NotImplementedError


def decode_frame(data: bytes) -> tuple[dict[str, object], bytes]:
    raise NotImplementedError


class OutputLog:
    """The retained bytes of one output generation."""

    def __init__(self, retain: int = RETAIN) -> None:
        raise NotImplementedError

    @property
    def first(self) -> int:
        raise NotImplementedError

    @property
    def end(self) -> int:
        raise NotImplementedError

    def append(self, data: bytes) -> None:
        raise NotImplementedError

    def read(self, start: int, limit: int) -> bytes:
        raise NotImplementedError


class Session:
    """The output of one session instance, shared among subscribed connections."""

    def __init__(
        self,
        instance: str,
        *,
        cols: int,
        rows: int,
        access: Access | None = None,
        wall_ms: Callable[[], int] = _wall_ms,
        monotonic: Callable[[], float] = time.monotonic,
        retain: int = RETAIN,
        window: int = WINDOW,
        max_payload: int = MAX_PAYLOAD,
        max_subscribers: int = MAX_SUBSCRIBERS,
        regen_interval: float = REGEN_INTERVAL,
    ) -> None:
        raise NotImplementedError

    @property
    def subscriber_count(self) -> int:
        raise NotImplementedError

    def input_state(self, key: Hashable) -> dict[str, object]:
        raise NotImplementedError

    def open(
        self, key: Hashable, panel_id: str, resume: tuple[int, int] | None
    ) -> list[Send]:
        raise NotImplementedError

    def ack(self, key: Hashable, out_gen: int, applied: int) -> list[Send]:
        raise NotImplementedError

    def close(self, key: Hashable) -> None:
        raise NotImplementedError

    def feed(self, data: bytes) -> list[Send]:
        raise NotImplementedError

    def wants_generation(self) -> bool:
        raise NotImplementedError

    def start_generation(self) -> list[Send]:
        raise NotImplementedError

    def resize(self, cols: int, rows: int) -> list[Send]:
        raise NotImplementedError

    def end(self, ended_at: str) -> list[Send]:
        raise NotImplementedError

    def status(self) -> list[Send]:
        raise NotImplementedError


class PtySource:
    """A tmux client on a pty; its output goes to on_data in batches."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cols: int,
        rows: int,
        on_data: Callable[[bytes], None],
        on_exit: Callable[[], None],
        loop: asyncio.AbstractEventLoop,
        env: Mapping[str, str] | None = None,
        openpty: Callable[[], tuple[int, int]] = os.openpty,
        set_winsize: Callable[[int, int, int], None] = set_winsize,
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        killpg: Callable[[int, int], None] = os.killpg,
        read: Callable[[int, int], bytes] = os.read,
    ) -> None:
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    def resize(self, cols: int, rows: int) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


SourceFactory = Callable[..., PtySource]


class PaneTerminal:
    """One tmux pane: its session, the tmux client feeding it, and reattaching."""

    def __init__(
        self,
        tmux: Tmux,
        pane_id: str,
        *,
        send: Callable[[list[Send]], None],
        loop: asyncio.AbstractEventLoop,
        access: Access | None = None,
        source: SourceFactory = PtySource,
        wall_ms: Callable[[], int] = _wall_ms,
        monotonic: Callable[[], float] = time.monotonic,
        now_iso: Callable[[], str] = _now_iso,
    ) -> None:
        raise NotImplementedError

    @property
    def session(self) -> Session:
        raise NotImplementedError

    def start(self) -> Session:
        raise NotImplementedError

    def open(
        self, key: Hashable, panel_id: str, resume: tuple[int, int] | None
    ) -> None:
        raise NotImplementedError

    def ack(self, key: Hashable, out_gen: int, applied: int) -> None:
        raise NotImplementedError

    def close(self, key: Hashable) -> None:
        raise NotImplementedError

    def resize(self, cols: int, rows: int) -> None:
        raise NotImplementedError

    def tick(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError


__all__ = [
    "BATCH_MAX",
    "CLOSE_WAIT",
    "MAX_HEADER",
    "MAX_PAYLOAD",
    "MAX_SESSIONS",
    "MAX_SUBSCRIBERS",
    "READ_CHUNK",
    "REGEN_INTERVAL",
    "RETAIN",
    "SEED_INPUT_ACCEPTED",
    "TERM",
    "WINDOW",
    "Access",
    "FrameError",
    "OutputLog",
    "PaneTerminal",
    "PtySource",
    "Send",
    "Session",
    "SessionFull",
    "SourceFactory",
    "ViewOnly",
    "decode_frame",
    "encode_frame",
    "instance_id",
    "set_winsize",
]
