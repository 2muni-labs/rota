"""Receive the contract relay's subscription in the workspace server (ADR 0057)."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

PROTOCOL: Final = 1
KNOWN: Final = {
    "status": 1,
    "show": 1,
    "events": 2,
    "doctor_checks": 1,
    "roadmap": 1,
    "versions": 2,
}
MAX_LINE: Final = 1 << 20
EVENT_KEEP: Final = 256
PING_EVERY: Final = 10.0
SILENCE_LIMIT: Final = 30.0
BACKOFF_FIRST: Final = 1.0
BACKOFF_MAX: Final = 10.0


class RelayProtocolError(Exception):
    """The relay sent something this server cannot follow."""


@dataclass(frozen=True, slots=True)
class Change:
    """One visible change: a contract item, new events or the connection."""

    kind: str
    key: str | None
    data: object


# What ends one connection: socket errors and silence (TimeoutError is an OSError),
# the end of the stream, bad JSON and a message the view refuses.
_LOST: Final = (OSError, EOFError, ValueError, RelayProtocolError)

# One kind's items by key, "" for an item without a key.
type _Items = dict[str, dict[str, object]]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _field(message: Mapping[str, object], name: str) -> object:
    if name not in message:
        raise RelayProtocolError(f"a relay message lacks {name!r}")
    return message[name]


def _count(message: Mapping[str, object], name: str) -> int:
    value = _field(message, name)
    if not _is_int(value) or value < 0:
        raise RelayProtocolError(f"{name!r} is not a count")
    return value


def _connection(connected: bool, stale_since: str | None) -> Change:
    data = {"connected": connected, "stale_since": stale_since}
    return Change("connection", None, data)


class ContractView:
    """The latest contract data, which kinds are disabled, and staleness."""

    def __init__(self, *, event_keep: int = EVENT_KEEP) -> None:
        self._event_keep = event_keep
        self._connected = False
        self._stale_since: str | None = None
        self._relay_gen: int | None = None
        self._seq: int | None = None
        self._kinds: tuple[str, ...] = ()
        self._disabled: dict[str, dict[str, object]] = {}
        self._items: dict[str, _Items] = {}
        self._events: list[object] = []
        self._cursor = 0
        self._clear_batch()

    def _clear_batch(self) -> None:
        """Forget the snapshot set that is still arriving."""
        self._batch: dict[str, _Items] = {}
        self._batch_events: list[object] = []
        self._batch_cursor = 0

    def hello(self, message: Mapping[str, object]) -> dict[str, object]:
        """Check the relay's hello and return the subscribe request."""
        protocol = message.get("protocol")
        generation = message.get("relay_gen")
        contracts = message.get("contracts")
        if message.get("type") != "hello":
            raise RelayProtocolError("the relay did not say hello")
        if not _is_int(protocol) or protocol != PROTOCOL:
            raise RelayProtocolError("the relay speaks another protocol")
        if not _is_int(generation) or generation < 1:
            raise RelayProtocolError("the relay generation is not valid")
        if not isinstance(contracts, Mapping):
            raise RelayProtocolError("the relay contracts are not an object")

        self._clear_batch()
        self._disabled = {
            kind: {"relay": contracts.get(kind), "known": known}
            for kind, known in KNOWN.items()
            if not _is_int(contracts.get(kind)) or contracts.get(kind) != known
        }
        self._kinds = tuple(kind for kind in KNOWN if kind not in self._disabled)
        self._items = {
            kind: self._items.get(kind, {}) for kind in self._kinds if kind != "events"
        }
        if "events" in self._disabled:
            self._events, self._cursor = [], 0
        if not self._kinds:
            raise RelayProtocolError("no contract version matches")

        # A sequence counts within one generation only, so drop it on a new one:
        # a connection lost before its snapshot must not resume with the old one.
        if generation != self._relay_gen:
            self._seq = None
        self._relay_gen = generation
        request: dict[str, object] = {"type": "subscribe", "kinds": list(self._kinds)}
        if self._seq is not None:
            request["resume"] = {"relay_gen": generation, "seq": self._seq}
        return request

    def receive(self, message: Mapping[str, object]) -> list[Change]:
        """Apply one relay message and return what became visible."""
        match message.get("type"):
            case "snapshot":
                self._snapshot(message)
                return []
            case "snapshot_end":
                return self._snapshot_end(_count(message, "seq"))
            case "resumed":
                if _count(message, "seq") != self._seq:
                    raise RelayProtocolError("resumed from another sequence")
                return [self._up()]
            case "update":
                return self._update(message)
            case "pong":
                return []
            case other:
                raise RelayProtocolError(f"unexpected relay message: {other!r}")

    def _item(
        self, message: Mapping[str, object]
    ) -> tuple[str, str | None, object, object]:
        """Check a snapshot or update and return kind, key, data and source_at."""
        _count(message, "seq")
        kind = _field(message, "kind")
        data = _field(message, "data")
        source_at = _field(message, "source_at")
        if not isinstance(kind, str) or kind not in self._kinds:
            raise RelayProtocolError(f"not a subscribed kind: {kind!r}")
        key = message.get("key")
        if key is not None and (not isinstance(key, str) or not key):
            raise RelayProtocolError("the key is not a string")
        if kind == "events":
            if not isinstance(data, list):
                raise RelayProtocolError("events data is not a list")
            _count(message, "cursor")
        elif data is not None and not isinstance(data, dict):
            raise RelayProtocolError(f"{kind} data is not an object")
        return kind, key, copy.deepcopy(data), source_at

    def _snapshot(self, message: Mapping[str, object]) -> None:
        kind, key, data, source_at = self._item(message)
        if kind == "events":
            self._batch_events = data
            self._batch_cursor = _count(message, "cursor")
        elif data is not None:
            item = {"data": data, "source_at": source_at}
            self._batch.setdefault(kind, {})[key or ""] = item

    def _snapshot_end(self, seq: int) -> list[Change]:
        changes: list[Change] = []
        for kind in self._kinds:
            if kind == "events":
                rows = self._recent(self._batch_events)
                if rows != self._events:
                    changes.append(Change(kind, None, copy.deepcopy(rows)))
                self._events, self._cursor = rows, self._batch_cursor
                continue
            old = self._items[kind]
            new = self._batch.get(kind, {})
            for key in sorted(old.keys() | new.keys()):
                if key not in new:
                    changes.append(Change(kind, key or None, None))
                elif key not in old or old[key]["data"] != new[key]["data"]:
                    data = copy.deepcopy(new[key]["data"])
                    changes.append(Change(kind, key or None, data))
            self._items[kind] = new
        self._seq = seq
        self._clear_batch()
        return [self._up(), *changes]

    def _update(self, message: Mapping[str, object]) -> list[Change]:
        kind, key, data, source_at = self._item(message)
        seq = _count(message, "seq")
        if self._seq is None or seq <= self._seq:
            raise RelayProtocolError("an update is out of order")
        self._seq = seq
        if kind == "events":
            self._events = self._recent([*self._events, *data])
            self._cursor = _count(message, "cursor")
            return [Change(kind, None, copy.deepcopy(data))]
        items = self._items[kind]
        if data is None:
            if items.pop(key or "", None) is None:
                return []
        else:
            items[key or ""] = {"data": data, "source_at": source_at}
        return [Change(kind, key, copy.deepcopy(data))]

    def _recent(self, rows: list[object]) -> list[object]:
        return rows[max(len(rows) - self._event_keep, 0) :]

    def _up(self) -> Change:
        self._connected, self._stale_since = True, None
        return _connection(True, None)

    def disconnected(self, at: str) -> list[Change]:
        """Keep the data, mark it stale since at, and drop a partial snapshot."""
        self._clear_batch()
        if not self._connected:
            return []
        self._connected, self._stale_since = False, at
        return [_connection(False, at)]

    def state(self) -> dict[str, object]:
        """Return a copy of everything held."""
        return copy.deepcopy(
            {
                "connected": self._connected,
                "stale_since": self._stale_since,
                "relay_gen": self._relay_gen,
                "seq": self._seq,
                "disabled": self._disabled,
                "items": self._items,
                "events": self._events,
                "cursor": self._cursor,
            }
        )


def _send(writer: asyncio.StreamWriter, message: Mapping[str, object]) -> None:
    writer.write((json.dumps(message, separators=(",", ":")) + "\n").encode())


async def _read(
    reader: asyncio.StreamReader, silence_limit: float
) -> dict[str, object]:
    """Return the next message, or raise one of _LOST."""
    line = await asyncio.wait_for(reader.readline(), silence_limit)
    if not line.endswith(b"\n"):
        raise EOFError("the relay closed the connection")
    try:
        message = json.loads(line)
    except RecursionError as exc:
        raise RelayProtocolError("a relay message is nested too deeply") from exc
    if not isinstance(message, dict):
        raise RelayProtocolError("a relay message is not an object")
    return message


async def _ping(writer: asyncio.StreamWriter, every: float) -> None:
    while not writer.is_closing():
        await asyncio.sleep(every)
        _send(writer, {"type": "ping"})


async def _session(
    path: Path,
    view: ContractView,
    on_change: Callable[[list[Change]], None],
    *,
    ping_every: float,
    silence_limit: float,
) -> bool:
    """Follow one connection until it is lost; return whether hello succeeded."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(path), limit=MAX_LINE), silence_limit
        )
    except OSError:
        return False
    greeted = False
    pinger: asyncio.Task[None] | None = None
    try:
        try:
            _send(writer, {"type": "hello", "protocol": PROTOCOL})
            request = view.hello(await _read(reader, silence_limit))
            greeted = True
            _send(writer, request)
        except _LOST:
            return greeted
        pinger = asyncio.create_task(_ping(writer, ping_every))
        while True:
            try:
                changes = view.receive(await _read(reader, silence_limit))
            except _LOST:
                return greeted
            # Outside the try: a failing callback is not a lost connection.
            if changes:
                on_change(changes)
    finally:
        if pinger is not None:
            pinger.cancel()
        # Nothing unsent matters, and a stuck relay must not keep the socket open.
        writer.transport.abort()


async def follow(
    path: Path,
    view: ContractView,
    on_change: Callable[[list[Change]], None],
    *,
    stop: asyncio.Event,
    now: Callable[[], str] = _now,
    ping_every: float = PING_EVERY,
    silence_limit: float = SILENCE_LIMIT,
    backoff_first: float = BACKOFF_FIRST,
    backoff_max: float = BACKOFF_MAX,
) -> None:
    """Follow the relay until stop is set, reconnecting with backoff."""
    delay = backoff_first
    stopped = asyncio.create_task(stop.wait())
    try:
        while not stop.is_set():
            session = asyncio.create_task(
                _session(
                    path,
                    view,
                    on_change,
                    ping_every=ping_every,
                    silence_limit=silence_limit,
                )
            )
            try:
                await asyncio.wait(
                    {session, stopped}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                if not session.done():
                    session.cancel()
                    await asyncio.wait({session})
            greeted = not session.cancelled() and session.result()
            if stop.is_set():
                return
            changes = view.disconnected(now())
            if changes:
                on_change(changes)
            if greeted:
                delay = backoff_first
            await asyncio.wait({stopped}, timeout=delay)
            delay = min(delay * 2, backoff_max)
    finally:
        stopped.cancel()
