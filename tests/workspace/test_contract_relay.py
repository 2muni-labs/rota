"""Workspace side of the contract relay (m-ws-contract, ADR 0057)."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from rota.workspace import contract
from rota.workspace.contract import (
    KNOWN,
    PROTOCOL,
    Change,
    ContractView,
    RelayProtocolError,
)

AT = "2026-12-10T01:00:00+00:00"
CONN_UP = Change("connection", None, {"connected": True, "stale_since": None})


def relay_hello(gen: int = 7, **contracts: int) -> dict[str, object]:
    return {
        "type": "hello",
        "protocol": PROTOCOL,
        "relay_gen": gen,
        "contracts": {**KNOWN, **contracts},
    }


def data(n: int = 1) -> dict[str, object]:
    return {"ok": True, "schema_version": 1, "n": n}


def snap(
    seq: int, kind: str, key: str | None = None, value: object = None
) -> dict[str, object]:
    m: dict[str, object] = {"type": "snapshot", "seq": seq, "kind": kind}
    if key is not None:
        m["key"] = key
    m["data"] = data() if value is None else value
    m["source_at"] = AT
    return m


def events_snap(
    seq: int, rows: list[dict[str, object]], cursor: int
) -> dict[str, object]:
    return {
        "type": "snapshot",
        "seq": seq,
        "kind": "events",
        "data": rows,
        "cursor": cursor,
        "source_at": AT,
    }


def end(seq: int) -> dict[str, object]:
    return {"type": "snapshot_end", "seq": seq}


def upd(
    seq: int, kind: str, key: str | None = None, value: object = "x"
) -> dict[str, object]:
    m: dict[str, object] = {"type": "update", "seq": seq, "kind": kind}
    if key is not None:
        m["key"] = key
    m["data"] = data(seq) if value == "x" else value
    m["source_at"] = AT
    return m


def row(n: int) -> dict[str, object]:
    return {"schema_version": 2, "id": n}


def connected_view(seq: int = 3) -> ContractView:
    view = ContractView()
    view.hello(relay_hello())
    view.receive(snap(seq, "status"))
    view.receive(snap(seq, "show", "rota/a"))
    view.receive(events_snap(seq, [row(1)], 1))
    view.receive(end(seq))
    return view


# --- constants -----------------------------------------------------------------


def test_constants() -> None:
    assert PROTOCOL == 1
    assert KNOWN == {
        "status": 1,
        "show": 1,
        "events": 2,
        "doctor_checks": 1,
        "roadmap": 1,
        "versions": 2,
    }
    assert contract.MAX_LINE == 1 << 20 and contract.EVENT_KEEP == 256
    assert (contract.PING_EVERY, contract.SILENCE_LIMIT) == (10.0, 30.0)
    assert (contract.BACKOFF_FIRST, contract.BACKOFF_MAX) == (1.0, 10.0)


# --- hello ---------------------------------------------------------------------


def test_initial_state() -> None:
    assert ContractView().state() == {
        "connected": False,
        "stale_since": None,
        "relay_gen": None,
        "seq": None,
        "disabled": {},
        "items": {},
        "events": [],
        "cursor": 0,
    }


def test_hello_subscribes_to_every_matching_kind() -> None:
    view = ContractView()
    assert view.hello(relay_hello()) == {"type": "subscribe", "kinds": list(KNOWN)}
    state = view.state()
    assert (state["relay_gen"], state["connected"]) == (7, False)


def test_a_mismatched_contract_disables_only_that_kind() -> None:
    view = ContractView()
    message = relay_hello(roadmap=2)
    del message["contracts"]["versions"]  # type: ignore[attr-defined]
    request = view.hello(message)
    assert request["kinds"] == ["status", "show", "events", "doctor_checks"]
    assert view.state()["disabled"] == {
        "roadmap": {"relay": 2, "known": 1},
        "versions": {"relay": None, "known": 2},
    }
    view.receive(end(0))
    assert set(view.state()["items"]) == {"status", "show", "doctor_checks"}  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "message",
    [
        {"type": "hello", "protocol": 2, "relay_gen": 1, "contracts": KNOWN},
        {"type": "hello", "protocol": 1, "relay_gen": 0, "contracts": KNOWN},
        {"type": "hello", "protocol": 1, "relay_gen": True, "contracts": KNOWN},
        {"type": "hello", "protocol": 1, "relay_gen": 1, "contracts": []},
        {"type": "hello", "protocol": 1, "relay_gen": 1},
        {"type": "error", "code": "protocol_mismatch", "protocol": 1},
        {
            "type": "hello",
            "protocol": 1,
            "relay_gen": 1,
            "contracts": {k: 99 for k in KNOWN},
        },
    ],
)
def test_a_bad_hello_is_refused(message: dict[str, object]) -> None:
    with pytest.raises(RelayProtocolError):
        ContractView().hello(message)


def test_resume_only_within_the_same_generation() -> None:
    view = connected_view(seq=3)
    view.receive(upd(5, "status"))
    view.disconnected(AT)
    assert view.hello(relay_hello(7)) == {
        "type": "subscribe",
        "kinds": list(KNOWN),
        "resume": {"relay_gen": 7, "seq": 5},
    }
    view.disconnected(AT)
    assert "resume" not in view.hello(relay_hello(8))
    assert view.state()["relay_gen"] == 8


def test_no_resume_before_any_snapshot() -> None:
    view = ContractView()
    view.hello(relay_hello(7))
    view.disconnected(AT)
    assert "resume" not in view.hello(relay_hello(7))


# --- snapshot ------------------------------------------------------------------


def test_a_snapshot_shows_only_at_its_end() -> None:
    view = ContractView()
    view.hello(relay_hello())
    assert view.receive(snap(4, "status")) == []
    assert view.receive(snap(4, "show", "rota/b", data(2))) == []
    assert view.receive(snap(4, "show", "rota/a")) == []
    assert view.receive(events_snap(4, [row(1), row(2)], 2)) == []
    assert view.state()["connected"] is False
    assert view.state()["items"] == {k: {} for k in KNOWN if k != "events"}
    changes = view.receive(end(4))
    assert changes == [
        CONN_UP,
        Change("status", None, data()),
        Change("show", "rota/a", data()),
        Change("show", "rota/b", data(2)),
        Change("events", None, [row(1), row(2)]),
    ]
    state = view.state()
    assert (state["connected"], state["seq"], state["cursor"]) == (True, 4, 2)
    assert state["items"]["show"] == {  # type: ignore[index]
        "rota/a": {"data": data(), "source_at": AT},
        "rota/b": {"data": data(2), "source_at": AT},
    }
    assert state["items"]["status"] == {"": {"data": data(), "source_at": AT}}  # type: ignore[index]
    assert state["items"]["roadmap"] == {}  # type: ignore[index]
    assert state["events"] == [row(1), row(2)]


def test_a_new_snapshot_replaces_and_reports_only_differences() -> None:
    view = connected_view(seq=3)
    view.disconnected(AT)
    view.hello(relay_hello(9))
    view.receive(snap(1, "status"))
    view.receive(snap(1, "show", "rota/c"))
    view.receive(events_snap(1, [row(1)], 1))
    changes = view.receive(end(1))
    assert changes == [
        CONN_UP,
        Change("show", "rota/a", None),
        Change("show", "rota/c", data()),
    ]
    assert list(view.state()["items"]["show"]) == ["rota/c"]  # type: ignore[index]
    assert view.state()["seq"] == 1


def test_events_keep_only_the_most_recent() -> None:
    view = ContractView(event_keep=3)
    view.hello(relay_hello())
    view.receive(events_snap(2, [row(1), row(2)], 2))
    view.receive(end(2))
    assert view.receive({**upd(3, "events", value=[row(3), row(4)]), "cursor": 4}) == [
        Change("events", None, [row(3), row(4)])
    ]
    state = view.state()
    assert state["events"] == [row(2), row(3), row(4)] and state["cursor"] == 4


# --- updates -------------------------------------------------------------------


def test_updates_change_and_remove_items() -> None:
    view = connected_view(seq=3)
    assert view.receive(upd(6, "show", "rota/a")) == [Change("show", "rota/a", data(6))]
    assert view.receive(upd(7, "show", "rota/a", None)) == [
        Change("show", "rota/a", None)
    ]
    assert view.receive(upd(8, "show", "rota/zz", None)) == []
    assert view.state()["items"]["show"] == {}  # type: ignore[index]
    assert view.state()["seq"] == 8
    assert view.receive({"type": "pong"}) == []


@pytest.mark.parametrize(
    "message",
    [
        upd(3, "status"),
        upd(2, "status"),
        {"type": "error", "code": "bad_request"},
        {"type": "surprise"},
        {"type": "update", "seq": 9, "kind": "status"},
        {"type": "update", "seq": 9},
        upd(9, "unknown"),
    ],
)
def test_bad_messages_are_protocol_errors(message: dict[str, object]) -> None:
    view = connected_view(seq=3)
    with pytest.raises(RelayProtocolError):
        view.receive(message)


def test_an_update_for_a_disabled_kind_is_an_error() -> None:
    view = ContractView()
    view.hello(relay_hello(roadmap=2))
    view.receive(end(1))
    with pytest.raises(RelayProtocolError):
        view.receive(upd(2, "roadmap", "rota"))


def test_resumed_must_match_the_held_sequence() -> None:
    view = connected_view(seq=3)
    view.disconnected(AT)
    view.hello(relay_hello(7))
    assert view.receive({"type": "resumed", "seq": 3}) == [CONN_UP]
    assert view.state()["connected"] is True
    view.disconnected(AT)
    view.hello(relay_hello(7))
    with pytest.raises(RelayProtocolError):
        view.receive({"type": "resumed", "seq": 2})


# --- disconnect ----------------------------------------------------------------


def test_disconnect_keeps_data_and_marks_it_stale() -> None:
    view = connected_view(seq=3)
    before = view.state()["items"]
    assert view.disconnected(AT) == [
        Change("connection", None, {"connected": False, "stale_since": AT})
    ]
    assert view.disconnected("later") == []
    state = view.state()
    assert (state["connected"], state["stale_since"]) == (False, AT)
    assert state["items"] == before


def test_disconnect_drops_a_partial_snapshot() -> None:
    view = connected_view(seq=3)
    view.disconnected(AT)
    view.hello(relay_hello(8))
    view.receive(snap(1, "show", "rota/new"))
    view.disconnected("later")
    view.hello(relay_hello(8))
    changes = view.receive(end(1))
    assert Change("show", "rota/new", data()) not in changes
    assert view.state()["items"]["show"] == {}  # type: ignore[index]


def test_state_is_a_copy() -> None:
    view = connected_view(seq=3)
    state = view.state()
    state["items"]["show"]["rota/a"]["data"]["n"] = 99  # type: ignore[index]
    state["events"].append(row(9))  # type: ignore[attr-defined]
    assert view.state()["items"]["show"]["rota/a"]["data"] == data()  # type: ignore[index]
    assert view.state()["events"] == [row(1)]


# --- follow --------------------------------------------------------------------


class FakeRelay:
    """Serves one scripted session per connection over socketpair streams."""

    def __init__(
        self,
        sessions: list[
            Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]
        ],
    ) -> None:
        self.sessions = sessions
        self.connects: list[tuple[str, int]] = []
        self.tasks: list[asyncio.Task[None]] = []

    async def open(
        self, path: str, *, limit: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        self.connects.append((path, limit))
        if not self.sessions:
            raise ConnectionRefusedError("no relay")
        session = self.sessions.pop(0)
        near, far = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=far)
        relay_reader, relay_writer = await asyncio.open_connection(sock=near)
        self.tasks.append(asyncio.create_task(session(relay_reader, relay_writer)))
        return reader, writer


async def read_json(reader: asyncio.StreamReader) -> dict[str, object]:
    line = await asyncio.wait_for(reader.readline(), 5)
    assert line.endswith(b"\n")
    message = json.loads(line)
    assert line == (json.dumps(message, separators=(",", ":")) + "\n").encode()
    return message


def send(writer: asyncio.StreamWriter, *messages: dict[str, object]) -> None:
    for m in messages:
        writer.write(json.dumps(m).encode() + b"\n")


def run_follow(
    monkeypatch: pytest.MonkeyPatch,
    relay: FakeRelay,
    until: Callable[[list[list[Change]]], bool],
    **kwargs: object,
) -> tuple[list[list[Change]], ContractView]:
    monkeypatch.setattr(asyncio, "open_unix_connection", relay.open)
    seen: list[list[Change]] = []
    view = ContractView()

    async def main() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            contract.follow(
                Path("/relay/relay.sock"),
                view,
                seen.append,
                stop=stop,
                now=lambda: AT,
                **kwargs,  # type: ignore[arg-type]
            )
        )
        for _ in range(500):
            await asyncio.sleep(0.01)
            if until(seen) or task.done():
                break
        stop.set()
        await asyncio.wait_for(task, 5)
        for t in relay.tasks:
            t.cancel()

    asyncio.run(main())
    return seen, view


def test_follow_handshakes_and_passes_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[dict[str, object]] = []

    async def session(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        received.append(await read_json(r))
        send(w, relay_hello())
        await w.drain()
        received.append(await read_json(r))
        send(w, snap(2, "status"), end(2), upd(3, "status"))
        await w.drain()
        await asyncio.sleep(10)

    relay = FakeRelay([session])
    seen, view = run_follow(monkeypatch, relay, lambda s: len(s) >= 2)
    assert relay.connects == [("/relay/relay.sock", contract.MAX_LINE)]
    assert received == [
        {"type": "hello", "protocol": PROTOCOL},
        {"type": "subscribe", "kinds": list(KNOWN)},
    ]
    assert seen[0] == [CONN_UP, Change("status", None, data())]
    assert seen[1] == [Change("status", None, data(3))]
    assert all(batch for batch in seen)
    assert view.state()["seq"] == 3


def test_follow_reconnects_and_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    second: list[dict[str, object]] = []

    async def first(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await read_json(r)
        send(w, relay_hello(7))
        await read_json(r)
        send(w, snap(4, "status"), end(4))
        await w.drain()
        w.close()

    async def again(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await read_json(r)
        send(w, relay_hello(7))
        await w.drain()
        second.append(await read_json(r))
        send(w, {"type": "resumed", "seq": 4})
        await w.drain()
        await asyncio.sleep(10)

    relay = FakeRelay([first, again])
    seen, _ = run_follow(
        monkeypatch, relay, lambda s: len(s) >= 3, backoff_first=0.01, backoff_max=0.02
    )
    assert second == [
        {
            "type": "subscribe",
            "kinds": list(KNOWN),
            "resume": {"relay_gen": 7, "seq": 4},
        }
    ]
    assert seen[1] == [
        Change("connection", None, {"connected": False, "stale_since": AT})
    ]
    assert seen[2] == [CONN_UP]


def test_follow_backs_off_while_the_relay_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times: list[float] = []

    async def refused(path: str, *, limit: int) -> tuple[object, object]:
        times.append(asyncio.get_running_loop().time())
        raise ConnectionRefusedError("no relay")

    monkeypatch.setattr(asyncio, "open_unix_connection", refused)

    async def main() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            contract.follow(
                Path("/r.sock"),
                ContractView(),
                lambda c: pytest.fail(f"no change expected: {c}"),
                stop=stop,
                now=lambda: AT,
                backoff_first=0.05,
                backoff_max=0.2,
            )
        )
        while len(times) < 6:
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, 5)

    asyncio.run(main())
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)][:5]
    for gap, expected in zip(gaps, [0.05, 0.1, 0.2, 0.2, 0.2], strict=True):
        assert expected * 0.9 <= gap < expected + 0.15, gaps


def test_follow_drops_a_silent_relay_and_pings(monkeypatch: pytest.MonkeyPatch) -> None:
    pings: list[dict[str, object]] = []

    async def quiet(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await read_json(r)
        send(w, relay_hello())
        await read_json(r)
        send(w, end(0))
        await w.drain()
        while True:
            message = await read_json(r)
            pings.append(message)

    relay = FakeRelay([quiet])
    seen, _ = run_follow(
        monkeypatch,
        relay,
        lambda s: len(s) >= 2,
        ping_every=0.05,
        silence_limit=0.3,
        backoff_first=5.0,
    )
    assert pings and all(p == {"type": "ping"} for p in pings)
    assert seen[1] == [
        Change("connection", None, {"connected": False, "stale_since": AT})
    ]


def test_follow_drops_a_relay_that_breaks_the_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await read_json(r)
        send(w, relay_hello())
        await read_json(r)
        send(w, end(5))
        await w.drain()
        w.write(b"not json\n")
        await w.drain()
        await asyncio.sleep(10)

    relay = FakeRelay([broken])
    seen, view = run_follow(
        monkeypatch, relay, lambda s: len(s) >= 2, backoff_first=5.0
    )
    assert seen[1] == [
        Change("connection", None, {"connected": False, "stale_since": AT})
    ]
    assert view.state()["stale_since"] == AT


def test_follow_stops_quietly(monkeypatch: pytest.MonkeyPatch) -> None:
    async def session(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await read_json(r)
        send(w, relay_hello())
        await read_json(r)
        send(w, end(1))
        await w.drain()
        await asyncio.sleep(10)

    relay = FakeRelay([session])
    seen, view = run_follow(monkeypatch, relay, lambda s: len(s) >= 1)
    assert seen == [[CONN_UP]]
    assert view.state()["connected"] is True


def test_a_refused_hello_disconnects_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refusing(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await read_json(r)
        send(w, {"type": "error", "code": "protocol_mismatch", "protocol": 2})
        await w.drain()
        w.close()

    async def fine(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        await read_json(r)
        send(w, relay_hello())
        await read_json(r)
        send(w, end(1))
        await w.drain()
        await asyncio.sleep(10)

    relay = FakeRelay([refusing, fine])
    seen, _ = run_follow(monkeypatch, relay, lambda s: len(s) >= 1, backoff_first=0.01)
    assert seen[0] == [CONN_UP]
    assert len(relay.connects) == 2
