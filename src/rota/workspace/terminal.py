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
import json
import os
import re
import signal
import struct
import subprocess
import termios
import time
from collections.abc import Callable, Hashable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from rota.workspace.tmux import PaneIdentity, Tmux, TmuxError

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

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_HEADER_KEYS = ("instance", "out_gen", "offset")
_MAX_SIZE = 1000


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


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_size(cols: object, rows: object) -> None:
    for value in (cols, rows):
        if not _is_int(value) or not 1 <= value <= _MAX_SIZE:  # type: ignore[operator]
            raise ValueError(f"terminal size out of range: {cols}x{rows}")


def _check_header(instance: object, out_gen: object, offset: object) -> None:
    if not isinstance(instance, str) or _ID.fullmatch(instance) is None:
        raise FrameError("instance is not a contract id")
    if not _is_int(out_gen) or out_gen < 1:  # type: ignore[operator]
        raise FrameError("out_gen must be an integer of at least 1")
    if not _is_int(offset) or offset < 0:  # type: ignore[operator]
        raise FrameError("offset must be a non-negative integer")


def instance_id(identity: PaneIdentity) -> str:
    window = identity.window_id.removeprefix("@")
    pane = identity.pane_id.removeprefix("%")
    return f"i-{identity.server_pid}-{window}-{pane}-{identity.pane_pid}"


def encode_frame(instance: str, out_gen: int, offset: int, payload: bytes) -> bytes:
    _check_header(instance, out_gen, offset)
    if not payload or len(payload) > MAX_PAYLOAD:
        raise FrameError("payload must hold 1 to MAX_PAYLOAD bytes")
    header = json.dumps(
        {"instance": instance, "out_gen": out_gen, "offset": offset},
        separators=(",", ":"),
    ).encode("utf-8")
    if len(header) > MAX_HEADER:
        raise FrameError("header is longer than MAX_HEADER")
    return len(header).to_bytes(4, "big") + header + bytes(payload)


def decode_frame(data: bytes) -> tuple[dict[str, object], bytes]:
    if len(data) < 4:
        raise FrameError("frame is shorter than its length prefix")
    size = int.from_bytes(data[:4], "big")
    if size == 0 or size > MAX_HEADER or 4 + size > len(data):
        raise FrameError("header length out of range")
    try:
        header = json.loads(bytes(data[4 : 4 + size]).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise FrameError("header is not UTF-8 JSON") from error
    if not isinstance(header, dict) or set(header) != set(_HEADER_KEYS):
        raise FrameError("header must hold exactly instance, out_gen and offset")
    _check_header(header["instance"], header["out_gen"], header["offset"])
    return header, bytes(data[4 + size :])


class OutputLog:
    """The retained bytes of one output generation."""

    def __init__(self, retain: int = RETAIN) -> None:
        self._retain = retain
        self._buf = bytearray()
        self._first = 0
        self._end = 0

    @property
    def first(self) -> int:
        return self._first

    @property
    def end(self) -> int:
        return self._end

    def append(self, data: bytes) -> None:
        if not data:
            return
        self._buf += data
        self._end += len(data)
        extra = len(self._buf) - self._retain
        if extra > 0:
            del self._buf[:extra]
        self._first = self._end - len(self._buf)

    def read(self, start: int, limit: int) -> bytes:
        if not self._first <= start <= self._end or limit < 0:
            raise ValueError(f"read outside the log: {start} ({limit})")
        stop = min(self._end, start + limit)
        return bytes(self._buf[start - self._first : stop - self._first])


@dataclass
class _Sub:
    panel_id: str
    live: bool
    next: int = 0
    acked: int = 0
    resync_end: int | None = None
    missed: bool = False
    expired: bool = False
    # Opened on an ended instance whose seed is gone: no output follows.
    ended_view: bool = False

    @property
    def opened(self) -> bool:
        return self.live or self.expired or self.ended_view

    @property
    def waiting(self) -> bool:
        return not (self.live or self.expired or self.ended_view)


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
        self.instance = instance
        self.cols = cols
        self.rows = rows
        self.alive = True
        self.ended_at: str | None = None
        self._access: Access = access if access is not None else ViewOnly()
        self._wall_ms = wall_ms
        self._monotonic = monotonic
        self._retain = retain
        self._window = window
        self._max_payload = max_payload
        self._max_subscribers = max_subscribers
        self._regen_interval = regen_interval
        self.out_gen = max(1, wall_ms())
        self._log = OutputLog(retain)
        self._gen_started = monotonic()
        self._subs: dict[Hashable, _Sub] = {}

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)

    # --- messages -------------------------------------------------------------

    def input_state(self, key: Hashable) -> dict[str, object]:
        reason: str | None = None
        sub = self._subs.get(key)
        if not self.alive:
            reason = "instance_ended"
        else:
            reason = self._access.input_reason(key)
            if reason is None and sub is not None:
                if not sub.live or sub.resync_end is not None:
                    reason = "resyncing"
            if reason is None and not SEED_INPUT_ACCEPTED:
                reason = "unsupported_terminal_state"
        if reason is None:
            return {"open": True}
        return {"open": False, "reason": reason}

    def _opened(
        self, key: Hashable, sub: _Sub, mode: str, start: int, missed: bool
    ) -> Send:
        message: dict[str, object] = {
            "type": "term_opened",
            "panel_id": sub.panel_id,
            "instance": self.instance,
            "out_gen": self.out_gen,
            "mode": mode,
            "start": start,
            "cols": self.cols,
            "rows": self.rows,
            "alive": self.alive,
            "owner": self._access.owner(key),
            "input": self.input_state(key),
        }
        if mode == "seed":
            message["missed_before"] = missed
        if not self.alive:
            message["ended_at"] = self.ended_at
        return Send(key, message)

    def _status(self, key: Hashable) -> Send:
        message: dict[str, object] = {
            "type": "term_status",
            "instance": self.instance,
            "alive": self.alive,
            "cols": self.cols,
            "rows": self.rows,
            "owner": self._access.owner(key),
            "input": self.input_state(key),
        }
        if not self.alive:
            message["ended_at"] = self.ended_at
        return Send(key, message)

    def _reset(self, key: Hashable, reason: str) -> Send:
        return Send(
            key,
            {
                "type": "term_reset",
                "instance": self.instance,
                "out_gen": self.out_gen,
                "reason": reason,
            },
        )

    def _statuses(self) -> list[Send]:
        return [self._status(key) for key, sub in self._subs.items() if sub.opened]

    # --- output ---------------------------------------------------------------

    def _pump(self, key: Hashable, sub: _Sub) -> list[Send]:
        out: list[Send] = []
        end = self._log.end
        while sub.live and sub.next < end and sub.next - sub.acked < self._window:
            n = min(
                self._max_payload, self._window - (sub.next - sub.acked), end - sub.next
            )
            data = self._log.read(sub.next, n)
            out.append(
                Send(key, encode_frame(self.instance, self.out_gen, sub.next, data))
            )
            sub.next += n
        return out

    def open(
        self, key: Hashable, panel_id: str, resume: tuple[int, int] | None
    ) -> list[Send]:
        if key not in self._subs and len(self._subs) >= self._max_subscribers:
            raise SessionFull(f"{self.instance} has {len(self._subs)} subscribers")
        self._subs.pop(key, None)
        log = self._log
        if (
            resume is not None
            and resume[0] == self.out_gen
            and log.first <= resume[1] <= log.end
        ):
            cursor = resume[1]
            sub = _Sub(panel_id, live=True, next=cursor, acked=cursor)
            self._subs[key] = sub
            return [
                self._opened(key, sub, "continue", cursor, False),
                *self._pump(key, sub),
            ]
        if log.first == 0:
            sub = _Sub(panel_id, live=True, resync_end=max(log.end, 1))
            self._subs[key] = sub
            opened = self._opened(key, sub, "seed", 0, resume is not None)
            return [opened, *self._pump(key, sub)]
        if not self.alive:
            # No new generation comes for an ended instance (its last screen is
            # read-only), so answer now: the parser resets and no bytes follow.
            sub = _Sub(panel_id, live=False, ended_view=True)
            self._subs[key] = sub
            return [self._opened(key, sub, "seed", log.end, True)]
        self._subs[key] = _Sub(panel_id, live=False, missed=resume is not None)
        return []

    def ack(self, key: Hashable, out_gen: int, applied: int) -> list[Send]:
        sub = self._subs.get(key)
        if (
            sub is None
            or out_gen != self.out_gen
            or not sub.live
            or applied < sub.acked
            or applied > sub.next
        ):
            return []
        sub.acked = applied
        out: list[Send] = []
        if sub.resync_end is not None and sub.acked >= sub.resync_end:
            sub.resync_end = None
            out.append(self._status(key))
        out.extend(self._pump(key, sub))
        return out

    def close(self, key: Hashable) -> None:
        self._subs.pop(key, None)

    def feed(self, data: bytes) -> list[Send]:
        if not data:
            return []
        self._log.append(data)
        out: list[Send] = []
        for key, sub in self._subs.items():
            if not sub.live:
                continue
            if sub.next < self._log.first:
                sub.live = False
                sub.expired = True
                sub.resync_end = None
                continue
            out.extend(self._pump(key, sub))
        return out

    def wants_generation(self) -> bool:
        if not self.alive:
            return False
        if not any(
            sub.live is False and not sub.ended_view for sub in self._subs.values()
        ):
            return False
        return self._monotonic() - self._gen_started >= self._regen_interval

    def start_generation(self) -> list[Send]:
        self.out_gen = max(self.out_gen + 1, self._wall_ms())
        self._log = OutputLog(self._retain)
        self._gen_started = self._monotonic()
        out: list[Send] = []
        for key, sub in self._subs.items():
            if sub.ended_view:
                continue
            fresh = sub.waiting
            if not fresh:
                reason = "cursor_expired" if sub.expired else "new_generation"
                out.append(self._reset(key, reason))
            sub.live = True
            sub.expired = False
            sub.next = sub.acked = 0
            sub.resync_end = 1
            if fresh:
                out.append(self._opened(key, sub, "seed", 0, sub.missed))
        return out

    def resize(self, cols: int, rows: int) -> list[Send]:
        _check_size(cols, rows)
        self.cols = cols
        self.rows = rows
        return self._statuses()

    def end(self, ended_at: str) -> list[Send]:
        if not self.alive:
            return []
        self.alive = False
        self.ended_at = ended_at
        out: list[Send] = []
        for key, sub in self._subs.items():
            if sub.waiting:
                # It waited for a new generation that will not come.
                sub.ended_view = True
                out.append(self._opened(key, sub, "seed", self._log.end, True))
            else:
                out.append(self._status(key))
        return out

    def status(self) -> list[Send]:
        return self._statuses()


def _take_controlling_terminal() -> None:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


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
        write: Callable[[int, bytes], int] = os.write,
    ) -> None:
        self._argv = list(argv)
        self._cols = cols
        self._rows = rows
        self._on_data = on_data
        self._on_exit = on_exit
        self._loop = loop
        self._env = env
        self._openpty = openpty
        self._set_winsize = set_winsize
        self._popen = popen
        self._killpg = killpg
        self._read = read
        self._write = write
        self._master: int | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._closed = False

    def _environment(self) -> Mapping[str, str]:
        if self._env is not None:
            return self._env
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        env["TERM"] = TERM
        return env

    def start(self) -> None:
        master, slave = self._openpty()
        try:
            self._set_winsize(slave, self._cols, self._rows)
            proc = self._popen(
                self._argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=self._environment(),
                start_new_session=True,
                close_fds=True,
                preexec_fn=_take_controlling_terminal,
            )
        except Exception:
            os.close(master)
            os.close(slave)
            raise
        self._proc = proc
        slave_open = True
        try:
            os.close(slave)
            slave_open = False
            os.set_blocking(master, False)
            self._master = master
            self._loop.add_reader(master, self._readable)
        except Exception:
            self._closed = True
            self._master = None
            self._loop.remove_reader(master)
            os.close(master)
            if slave_open:
                os.close(slave)
            self._stop(proc)
            raise

    def _release(self) -> None:
        master = self._master
        if master is None:
            return
        self._master = None
        self._loop.remove_reader(master)
        os.close(master)

    def _readable(self) -> None:
        master = self._master
        if master is None:
            return
        chunks: list[bytes] = []
        total = 0
        ended = False
        while total < BATCH_MAX:
            try:
                data = self._read(master, READ_CHUNK)
            except BlockingIOError:
                break
            except OSError:
                ended = True
                break
            if not data:
                ended = True
                break
            chunks.append(data)
            total += len(data)
        if chunks:
            self._on_data(b"".join(chunks))
        if ended and self._master is not None and not self._closed:
            self._release()
            proc = self._proc
            if proc is not None and proc.poll() is None:
                try:
                    self._killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
            self._on_exit()

    def write(self, data: bytes) -> int:
        """Write to the tmux client's pty; OSError when there is no pty."""
        master = self._master
        if master is None or self._closed:
            raise OSError("the tmux client has no pty")
        return self._write(master, data)

    def reap(self) -> bool:
        proc = self._proc
        return proc is None or proc.poll() is not None

    def resize(self, cols: int, rows: int) -> None:
        if self._master is None:
            return
        self._set_winsize(self._master, cols, rows)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._release()
        if self._proc is not None:
            self._stop(self._proc)

    def _stop(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        self._signal(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=CLOSE_WAIT)
        except subprocess.TimeoutExpired:
            self._signal(proc.pid, signal.SIGKILL)
            proc.wait()

    def _signal(self, pid: int, number: int) -> None:
        try:
            self._killpg(pid, number)
        except ProcessLookupError:
            pass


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
        self._tmux = tmux
        self._pane_id = pane_id
        self._send = send
        self._loop = loop
        self._access = access
        self._factory = source
        self._wall_ms = wall_ms
        self._monotonic = monotonic
        self._now_iso = now_iso
        self._session: Session | None = None
        self._source: PtySource | None = None
        self._unreaped: list[PtySource] = []
        self._window_id = ""
        self._key: tuple[int, str, str, int] | None = None
        self._last_attach = 0.0
        self._group: str | None = None

    @property
    def session(self) -> Session:
        if self._session is None:
            raise RuntimeError("PaneTerminal.start() has not run")
        return self._session

    @property
    def group(self) -> str | None:
        """The instance's grouped session, once start() made it (ADR 0059)."""
        return self._group

    @property
    def unreaped(self) -> int:
        return len(self._unreaped)

    def _emit(self, sends: list[Send]) -> None:
        if sends:
            self._send(sends)

    def _new_source(self) -> PtySource:
        session = self.session
        holder: list[PtySource] = []

        def on_data(data: bytes) -> None:
            if holder and holder[0] is self._source:
                self._on_data(data)

        def on_exit() -> None:
            if holder and holder[0] is self._source:
                self._source = None
                self._unreaped.append(holder[0])

        group = self._group
        if group is None:
            raise RuntimeError("the grouped session is not open")
        source = self._factory(
            self._tmux.attach_argv(group),
            cols=session.cols,
            rows=session.rows,
            on_data=on_data,
            on_exit=on_exit,
            loop=self._loop,
        )
        holder.append(source)
        return source

    def start(self) -> Session:
        identity = self._tmux.identify(self._pane_id)
        self._tmux.set_window_manual(identity.window_id)
        self._window_id = identity.window_id
        self._key = identity.instance_key
        self._group = self._tmux.open_group(self._pane_id, identity.window_id)
        session = Session(
            instance_id(identity),
            cols=identity.width,
            rows=identity.height,
            access=self._access,
            wall_ms=self._wall_ms,
            monotonic=self._monotonic,
        )
        self._session = session
        if identity.dead:
            session.end(self._now_iso())
        self._last_attach = self._monotonic()
        source = self._new_source()
        self._source = source
        try:
            source.start()
        except OSError, subprocess.SubprocessError:
            self._source = None
        return session

    def _on_data(self, data: bytes) -> None:
        self._emit(self.session.feed(data))
        self._reattach()

    def _reattach(self) -> None:
        session = self.session
        # An ended instance is read-only: its last screen stays, and no new
        # client (which could attach to another process in the same window)
        # or new generation replaces it.
        if not session.alive:
            return
        due = (
            self._source is None
            and session.subscriber_count > 0
            and self._monotonic() - self._last_attach >= REGEN_INTERVAL
        )
        if not (session.wants_generation() or due):
            return
        self._last_attach = self._monotonic()
        group = self._group
        if group is None:
            return
        try:
            self._tmux.select_group_window(group, self._window_id)
        except TmuxError:
            return
        old = self._source
        self._source = None
        if old is not None:
            old.close()
        source = self._new_source()
        self._source = source
        self._emit(session.start_generation())
        try:
            source.start()
        except OSError, subprocess.SubprocessError:
            if self._source is source:
                self._source = None

    def open(
        self, key: Hashable, panel_id: str, resume: tuple[int, int] | None
    ) -> None:
        self._emit(self.session.open(key, panel_id, resume))
        self._reattach()

    def ack(self, key: Hashable, out_gen: int, applied: int) -> None:
        self._emit(self.session.ack(key, out_gen, applied))
        self._reattach()

    def close(self, key: Hashable) -> None:
        self.session.close(key)

    def write(self, data: bytes) -> int:
        """Input for the pane: OSError when it ended or no client is attached."""
        if not self.session.alive:
            raise OSError("the pane has ended")
        source = self._source
        if source is None:
            raise OSError("no tmux client is attached")
        return source.write(data)

    def resize(self, cols: int, rows: int) -> None:
        _check_size(cols, rows)
        session = self.session
        self._tmux.resize_window(self._window_id, cols, rows)
        if self._source is not None:
            self._source.resize(cols, rows)
        self._emit(session.resize(cols, rows))

    def tick(self) -> None:
        self._unreaped = [source for source in self._unreaped if not source.reap()]
        session = self.session
        try:
            identity = self._tmux.identify(self._pane_id)
        except TmuxError:
            gone = True
        else:
            gone = identity.dead or identity.instance_key != self._key
        if gone:
            self._emit(session.end(self._now_iso()))
        self._reattach()

    def stop(self) -> None:
        source = self._source
        self._source = None
        if source is not None:
            source.close()
        unreaped = self._unreaped
        self._unreaped = []
        for source in unreaped:
            source.close()
        group = self._group
        self._group = None
        if group is not None:
            self._tmux.kill_group(group)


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
