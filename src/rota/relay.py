"""Contract relay: keep output contract data and send changes to subscribers.

The workspace server cannot read state.db inside its sandbox profile, so this
pipeline-side process reads it and serves snapshots and updates over one Unix
socket (ADR 0057, technical design 4.15 "계약 중계기").
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import os
import sqlite3
import stat
import tempfile
import time
from collections import deque
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from rota import (
    config,
    credentials,
    events,
    render,
    roadmap,
    scheduler,
    show,
    store,
    versions,
)
from rota.models import Task, TaskState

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

_KEYED: Final = frozenset({"show", "roadmap"})
_FINISHED: Final = frozenset({TaskState.CLOSED, TaskState.DISCARDED})


class RelayError(Exception):
    """The relay cannot start: a bad directory, socket path or database."""


def relay_dir(rota_home: Path) -> Path:
    """Return the relay's directory under the rota home."""
    return rota_home / "relay"


def prepare_dir(directory: Path) -> Path:
    """Make the directory 0700, clear a stale socket and return the socket path."""
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        try:
            os.mkdir(directory, 0o700)
        except FileNotFoundError as exc:
            raise RelayError("중계기 디렉터리의 상위 디렉터리가 없습니다.") from exc
        except OSError as exc:
            raise RelayError(
                f"중계기 디렉터리를 만들지 못했습니다: {exc.strerror}"
            ) from exc
    else:
        if not stat.S_ISDIR(info.st_mode):
            raise RelayError("중계기 디렉터리 자리에 디렉터리가 아닌 것이 있습니다.")
    try:
        os.chmod(directory, 0o700)
    except OSError as exc:
        raise RelayError(
            f"중계기 디렉터리 권한을 맞추지 못했습니다: {exc.strerror}"
        ) from exc
    path = directory / SOCKET_NAME
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return path
    if not stat.S_ISSOCK(info.st_mode):
        raise RelayError("중계기 소켓 자리에 소켓이 아닌 것이 있습니다.")
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise RelayError(
            f"이전 중계기 소켓을 지우지 못했습니다: {exc.strerror}"
        ) from exc
    return path


def next_generation(directory: Path, *, now: Callable[[], float] = time.time) -> int:
    """Return and record a generation larger than the last one."""
    path = directory / GENERATION_FILE
    try:
        previous = int(path.read_text(encoding="utf-8").strip())
    except OSError, ValueError, UnicodeError:
        previous = 0
    previous = max(previous, 0)
    generation = max(previous + 1, int(now()))
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=f".{GENERATION_FILE}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(f"{generation}\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    return generation


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open state.db read-only and refuse a schema this rota does not know."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
    except sqlite3.Error as exc:
        raise RelayError(f"상태 데이터베이스를 열지 못했습니다: {exc}") from exc
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        conn.close()
        raise RelayError(f"상태 데이터베이스를 읽지 못했습니다: {exc}") from exc
    if version != len(store.MIGRATIONS):
        conn.close()
        raise RelayError(
            f"상태 데이터베이스 스키마 버전 {version}을 이 rota는 다루지 않습니다"
            f"(기대 {len(store.MIGRATIONS)})."
        )
    return conn


def wrap(kind: str, body: Mapping[str, object]) -> dict[str, object]:
    """Wrap a body as the CLI prints that contract command."""
    version = CONTRACTS[kind]
    first = {"ok": True, **body}
    return {"ok": first["ok"], "schema_version": version, **first}


def _contract(kind: str, body: Mapping[str, object]) -> dict[str, object]:
    """Return the wrapped body as the CLI's JSON output would read back."""
    text = json.dumps(wrap(kind, body), ensure_ascii=False)
    return json.loads(credentials.redact_secrets(text, []))


def status_body(conn: sqlite3.Connection, *, now: datetime) -> dict[str, object]:
    """Return the rota status body for every target."""
    tasks = store.list_tasks(conn, target=None)
    chains = scheduler.blocked_chains(conn, target=None)
    pauses = store.list_pauses(conn)
    return {
        "tasks": [render.status_row(task, now) for task in tasks],
        "blocked_chains": [asdict(chain) for chain in chains],
        "paused": [asdict(pause) for pause in pauses],
        "doctor": render.doctor_state(store.list_doctor_checks(conn), now),
    }


def doctor_checks_body(conn: sqlite3.Connection, *, now: datetime) -> dict[str, object]:
    """Return the stored doctor checks with last_at and stale."""
    checks = store.list_doctor_checks(conn)
    state = render.doctor_state(checks, now)
    return {
        "checks": [
            {
                "target": check.target,
                "item": check.item,
                "level": check.level,
                "at": check.at,
                "detail": check.detail,
            }
            for check in checks
        ],
        "last_at": state["last_at"],
        "stale": state["stale"],
    }


class Relay:
    """Contract data, its generation and sequence, and recent updates."""

    generation: int
    seq: int

    def __init__(
        self, generation: int, *, ring: int = RING, event_keep: int = EVENT_KEEP
    ) -> None:
        self.generation = generation
        self.seq = 0
        self._items: dict[tuple[str, str | None], tuple[dict[str, object], str]] = {}
        self._ring: deque[dict[str, object]] = deque(maxlen=ring)
        self._events: deque[dict[str, object]] = deque(maxlen=event_keep)
        self._events_at: str | None = None

    def put(
        self,
        kind: str,
        key: str | None,
        data: Mapping[str, object] | None,
        *,
        source_at: str,
    ) -> dict[str, object] | None:
        if kind not in KINDS or kind == "events":
            raise ValueError(f"unknown kind for put: {kind!r}")
        if kind in _KEYED:
            if not isinstance(key, str):
                raise ValueError(f"{kind} needs a string key")
        elif key is not None:
            raise ValueError(f"{kind} takes no key")
        slot = (kind, key)
        if data is None:
            if slot not in self._items:
                return None
            del self._items[slot]
            value: dict[str, object] | None = None
        else:
            value = copy.deepcopy(dict(data))
            stored = self._items.get(slot)
            if stored is not None and stored[0] == value:
                return None
            self._items[slot] = (value, source_at)
        self.seq += 1
        message: dict[str, object] = {"type": "update", "seq": self.seq, "kind": kind}
        if key is not None:
            message["key"] = key
        message["data"] = copy.deepcopy(value)
        message["source_at"] = source_at
        self._ring.append(message)
        return copy.deepcopy(message)

    def add_events(
        self, rows: Sequence[Mapping[str, object]], *, source_at: str
    ) -> dict[str, object] | None:
        if not rows:
            return None
        copied = [copy.deepcopy(dict(row)) for row in rows]
        self.seq += 1
        message: dict[str, object] = {
            "type": "update",
            "seq": self.seq,
            "kind": "events",
            "data": copied,
            "cursor": copied[-1]["id"],
            "source_at": source_at,
        }
        self._ring.append(message)
        self._events.extend(copy.deepcopy(copied))
        self._events_at = source_at
        return copy.deepcopy(message)

    def snapshot(self, kinds: Collection[str]) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        for kind in KINDS:
            if kind not in kinds:
                continue
            if kind == "events":
                data = [copy.deepcopy(row) for row in self._events]
                out.append(
                    {
                        "type": "snapshot",
                        "seq": self.seq,
                        "kind": "events",
                        "data": data,
                        "cursor": data[-1]["id"] if data else 0,
                        "source_at": self._events_at,
                    }
                )
                continue
            keys = (
                sorted(key for item_kind, key in self._items if item_kind == kind)
                if kind in _KEYED
                else ([None] if (kind, None) in self._items else [])
            )
            for key in keys:
                value, source_at = self._items[(kind, key)]
                message: dict[str, object] = {
                    "type": "snapshot",
                    "seq": self.seq,
                    "kind": kind,
                }
                if key is not None:
                    message["key"] = key
                message["data"] = copy.deepcopy(value)
                message["source_at"] = source_at
                out.append(message)
        out.append({"type": "snapshot_end", "seq": self.seq})
        return out

    def resume(
        self, kinds: Collection[str], generation: int, seq: int
    ) -> list[dict[str, object]]:
        possible = (
            generation == self.generation
            and 0 <= seq <= self.seq
            and (seq == self.seq or any(m["seq"] == seq + 1 for m in self._ring))
        )
        if not possible:
            return self.snapshot(kinds)
        out: list[dict[str, object]] = [{"type": "resumed", "seq": seq}]
        out.extend(
            copy.deepcopy(m)
            for m in self._ring
            if m["seq"] > seq and m["kind"] in kinds  # type: ignore[operator]
        )
        return out


class Outbox:
    """One connection's send queue, merging updates of the same item."""

    def __init__(self, limit: int = QUEUE_LIMIT) -> None:
        self.limit = limit
        self._queue: list[dict[str, object]] = []

    def push(self, message: Mapping[str, object]) -> bool:
        item = dict(message)
        if item.get("type") == "update" and item.get("kind") != "events":
            slot = (item.get("kind"), item.get("key"))
            self._queue = [
                m
                for m in self._queue
                if not (
                    m.get("type") == "update" and (m.get("kind"), m.get("key")) == slot
                )
            ]
        self._queue.append(item)
        return len(self._queue) <= self.limit

    def take(self) -> list[dict[str, object]]:
        taken, self._queue = self._queue, []
        return taken

    def _append(self, messages: Sequence[Mapping[str, object]]) -> None:
        """Add messages at the end without merging or the limit."""
        self._queue.extend(dict(m) for m in messages)

    def __len__(self) -> int:
        return len(self._queue)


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
        self.conn = conn
        self.relay = relay
        self.rota_home = rota_home
        self.targets = tuple(targets)
        self._roadmap = roadmap
        self._versions = versions
        self.version_files = tuple(version_files)
        self.clock = clock
        self._data_version: int | None = None
        self._tasks: dict[str, Task] = {}
        self._cursor = 0
        self._stats: tuple[tuple[int, int, int] | None, ...] = ()

    # -- helpers -----------------------------------------------------------------

    def _put(
        self,
        out: list[dict[str, object]],
        kind: str,
        key: str | None,
        data: Mapping[str, object] | None,
        at: datetime,
    ) -> None:
        message = self.relay.put(kind, key, data, source_at=at.isoformat())
        if message is not None:
            out.append(message)

    def _data_version_now(self) -> int:
        return int(self.conn.execute("PRAGMA data_version").fetchone()[0])

    def _status(self, out: list[dict[str, object]]) -> None:
        now = self.clock()
        body = status_body(self.conn, now=now)
        self._put(out, "status", None, _contract("status", body), now)

    def _doctor(self, out: list[dict[str, object]]) -> None:
        now = self.clock()
        body = doctor_checks_body(self.conn, now=now)
        self._put(out, "doctor_checks", None, _contract("doctor_checks", body), now)

    def _show(self, out: list[dict[str, object]], task: Task) -> None:
        now = self.clock()
        body = show.show_task(
            self.conn, task, config.target_paths(self.rota_home, task.target)
        )
        self._put(out, "show", f"{task.target}/{task.id}", _contract("show", body), now)

    def _events(self, out: list[dict[str, object]]) -> None:
        while True:
            now = self.clock()
            page = events.read_events(
                self.conn, since=self._cursor, target=None, limit=events.PAGE_SIZE
            )
            if not page:
                return
            self._cursor = int(page[-1]["id"])  # type: ignore[call-overload]
            message = self.relay.add_events(page, source_at=now.isoformat())
            if message is not None:
                out.append(message)

    def _roadmaps(self, out: list[dict[str, object]]) -> None:
        for target in self.targets:
            now = self.clock()
            try:
                body: Mapping[str, object] = self._roadmap(self.conn, target)
            except roadmap.RoadmapError as exc:
                failed: dict[str, object] = {
                    "ok": False,
                    "error": exc.error,
                    "message": exc.message,
                }
                if exc.error == "invalid_roadmap":
                    failed["problems"] = [asdict(p) for p in exc.problems]
                body = failed
            except Exception:
                body = {
                    "ok": False,
                    "error": "internal",
                    "message": "로드맵을 읽지 못했습니다.",
                }
            self._put(out, "roadmap", target, _contract("roadmap", body), now)

    def _versions_item(self, out: list[dict[str, object]]) -> None:
        now = self.clock()
        try:
            body: Mapping[str, object] = self._versions()
        except (versions.VersionsError, config.ConfigError) as exc:
            body = {"ok": False, "error": "refused", "message": str(exc)}
        except Exception:
            body = {
                "ok": False,
                "error": "internal",
                "message": "버전을 읽지 못했습니다.",
            }
        self._put(out, "versions", None, _contract("versions", body), now)

    def _file_stats(self) -> tuple[tuple[int, int, int] | None, ...]:
        stats: list[tuple[int, int, int] | None] = []
        for path in self.version_files:
            try:
                info = os.stat(path)
            except OSError:
                stats.append(None)
            else:
                stats.append((info.st_ino, info.st_size, info.st_mtime_ns))
        return tuple(stats)

    # -- public ------------------------------------------------------------------

    def prime(self) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        self._data_version = self._data_version_now()
        self._status(out)
        self._doctor(out)
        tasks = store.list_tasks(self.conn)
        self._tasks = {task.id: task for task in tasks}
        for task in tasks:
            self._show(out, task)
        self._events(out)
        self._roadmaps(out)
        self._versions_item(out)
        self._stats = self._file_stats()
        return out

    def poll_db(self) -> list[dict[str, object]]:
        current = self._data_version_now()
        if current == self._data_version:
            return []
        self._data_version = current
        out: list[dict[str, object]] = []
        self._status(out)
        self._doctor(out)
        tasks = store.list_tasks(self.conn)
        previous = self._tasks
        self._tasks = {task.id: task for task in tasks}
        for task in tasks:
            if previous.get(task.id) != task or task.state not in _FINISHED:
                self._show(out, task)
        for task_id, task in previous.items():
            if task_id not in self._tasks:
                self._put(out, "show", f"{task.target}/{task_id}", None, self.clock())
        self._events(out)
        self._roadmaps(out)
        return out

    def poll_files(self) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        self._status(out)
        self._doctor(out)
        self._roadmaps(out)
        stats = self._file_stats()
        if stats != self._stats:
            self._stats = stats
            self._versions_item(out)
        return out


def _encode(message: Mapping[str, object]) -> bytes:
    return (
        json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(eq=False)
class _Connection:
    outbox: Outbox
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    kinds: tuple[str, ...] | None = None
    finish: bool = False
    aborted: bool = False

    def send(self, *messages: Mapping[str, object]) -> None:
        self.outbox._append(messages)
        self.wake.set()


class _Close(Exception):
    """End the connection after what is queued is sent."""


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
        self.relay = relay
        self.write_timeout = write_timeout
        self.ping_timeout = ping_timeout
        self.max_line = max_line
        self.queue_limit = queue_limit
        self._connections: set[_Connection] = set()

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        connection = _Connection(Outbox(self.queue_limit))
        self._connections.add(connection)
        sender = asyncio.create_task(self._send_loop(connection, writer))
        serving = asyncio.create_task(self._serve(connection, reader))
        try:
            done, _ = await asyncio.wait(
                {sender, serving}, return_when=asyncio.FIRST_COMPLETED
            )
            if serving in done:
                connection.kinds = None
                self._connections.discard(connection)
                connection.finish = True
                connection.wake.set()
                with contextlib.suppress(Exception):
                    await sender
            else:
                serving.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await serving
        except Exception:
            pass
        finally:
            connection.kinds = None
            self._connections.discard(connection)
            for task in (sender, serving):
                if not task.done():
                    task.cancel()
            if connection.aborted:
                with contextlib.suppress(Exception):
                    writer.transport.abort()
            else:
                with contextlib.suppress(Exception):
                    writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), self.write_timeout)

    async def _send_loop(
        self, connection: _Connection, writer: asyncio.StreamWriter
    ) -> None:
        while True:
            if not connection.outbox:
                if connection.finish:
                    return
                connection.wake.clear()
                await connection.wake.wait()
                continue
            for message in connection.outbox.take():
                writer.write(_encode(message))
                try:
                    await asyncio.wait_for(writer.drain(), self.write_timeout)
                except TimeoutError:
                    connection.aborted = True
                    writer.transport.abort()
                    return

    async def _read_line(self, reader: asyncio.StreamReader) -> bytes | None:
        """Return one line, None at the end, or raise _Close after an error."""
        try:
            line = await asyncio.wait_for(reader.readuntil(b"\n"), self.ping_timeout)
        except asyncio.LimitOverrunError:
            raise _Close("line_too_long") from None
        except asyncio.IncompleteReadError, TimeoutError, ConnectionError:
            return None
        if len(line) > self.max_line:
            raise _Close("line_too_long")
        return line

    async def _serve(
        self, connection: _Connection, reader: asyncio.StreamReader
    ) -> None:
        try:
            await self._conversation(connection, reader)
        except _Close as close:
            code = str(close)
            if code == "protocol_mismatch":
                connection.send({"type": "error", "code": code, "protocol": PROTOCOL})
            else:
                connection.send({"type": "error", "code": code})

    async def _conversation(
        self, connection: _Connection, reader: asyncio.StreamReader
    ) -> None:
        line = await self._read_line(reader)
        if line is None:
            return
        hello = _parse(line)
        if set(hello) != {"type", "protocol"} or hello["type"] != "hello":
            raise _Close("bad_request")
        protocol = hello["protocol"]
        if not isinstance(protocol, int) or isinstance(protocol, bool):
            raise _Close("bad_request")
        if protocol != PROTOCOL:
            raise _Close("protocol_mismatch")
        connection.send(
            {
                "type": "hello",
                "protocol": PROTOCOL,
                "relay_gen": self.relay.generation,
                "contracts": dict(CONTRACTS),
            }
        )
        subscribed = False
        while True:
            line = await self._read_line(reader)
            if line is None:
                return
            request = _parse(line)
            kind = request.get("type")
            if kind == "ping" and set(request) == {"type"}:
                connection.send({"type": "pong"})
                continue
            if kind == "subscribe" and not subscribed:
                kinds, resume = _subscription(request)
                subscribed = True
                if resume is None:
                    messages = self.relay.snapshot(kinds)
                else:
                    messages = self.relay.resume(kinds, resume[0], resume[1])
                connection.kinds = kinds
                connection.send(*messages)
                continue
            raise _Close("bad_request")

    def publish(self, messages: Sequence[Mapping[str, object]]) -> None:
        for connection in list(self._connections):
            kinds = connection.kinds
            if kinds is None:
                continue
            pushed = False
            for message in messages:
                if message.get("kind") not in kinds:
                    continue
                pushed = True
                if not connection.outbox.push(message):
                    connection.outbox.take()
                    connection.outbox._append(self.relay.snapshot(kinds))
                    break
            if pushed:
                connection.wake.set()


def _parse(line: bytes) -> dict[str, object]:
    try:
        value = json.loads(line.decode("utf-8"))
    except UnicodeDecodeError, ValueError:
        raise _Close("bad_request") from None
    if not isinstance(value, dict):
        raise _Close("bad_request")
    return value


def _subscription(
    request: Mapping[str, object],
) -> tuple[tuple[str, ...], tuple[int, int] | None]:
    if not set(request) <= {"type", "kinds", "resume"} or "kinds" not in request:
        raise _Close("bad_request")
    kinds = request["kinds"]
    if (
        not isinstance(kinds, list)
        or not kinds
        or not all(isinstance(k, str) and k in KINDS for k in kinds)
        or len(set(kinds)) != len(kinds)
    ):
        raise _Close("bad_request")
    if "resume" not in request:
        return tuple(kinds), None
    resume = request["resume"]
    if (
        not isinstance(resume, dict)
        or set(resume) != {"relay_gen", "seq"}
        or not _is_count(resume["relay_gen"])
        or not _is_count(resume["seq"])
    ):
        raise _Close("bad_request")
    return tuple(kinds), (resume["relay_gen"], resume["seq"])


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
    socket_path = prepare_dir(directory)
    server.publish(watcher.prime())
    unix = await asyncio.start_unix_server(
        server.handle, path=str(socket_path), limit=MAX_LINE
    )
    stop = stop if stop is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    try:
        os.chmod(socket_path, 0o600)
        next_files = loop.time() + file_poll
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), db_poll)
            if stop.is_set():
                break
            server.publish(watcher.poll_db())
            if loop.time() >= next_files:
                server.publish(watcher.poll_files())
                next_files = loop.time() + file_poll
    finally:
        unix.close()
        close_clients = getattr(unix, "close_clients", None)
        if close_clients is not None:
            close_clients()
        with contextlib.suppress(Exception):
            await unix.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(socket_path)
