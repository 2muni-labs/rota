"""The workspace server's application (m-ws-app, technical design 4.15).

A real state.Workspace on a temporary file and a real ContractView fed with
relay messages; the tmux listing, the input lock and the connections are fakes.
Every message the application sends is checked against the protocol schema.
"""

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import pytest

from rota.workspace import app as app_module
from rota.workspace import auth, input, state, tmux
from rota.workspace.app import AppConfig, WorkspaceApp
from rota.workspace.contract import Change, ContractView
from rota.workspace.server import Hello, Welcome
from rota.workspace.state import STATE_FILE, Workspace
from rota.workspace.tmux import PaneEntry, TmuxError
from test_contract_relay import end, relay_hello, snap, upd

CONTRACT = Path(__file__).resolve().parents[2] / "schemas" / "workspace"
SCHEMA = json.loads((CONTRACT / "protocol.v1.json").read_text(encoding="utf-8"))


def validator(definition: str) -> jsonschema.Draft202012Validator:
    s = dict(SCHEMA)
    s.pop("oneOf")
    s["$ref"] = f"#/$defs/{definition}"
    return jsonschema.Draft202012Validator(s)


SERVER = validator("server")
TIMEOUT = 5.0


@dataclass
class FakeClient:
    conn_gen: int
    access: str = "input"
    sent: list[dict[str, object]] = field(default_factory=list)
    ended: bool = False

    @property
    def device(self) -> auth.Device:
        return auth.Device(f"node{self.conn_gen}", f"dev{self.conn_gen}", self.access)  # type: ignore[arg-type]

    def send(self, message: dict[str, object]) -> None:
        SERVER.validate(message)
        self.sent.append(message)

    def types(self) -> list[object]:
        return [m["type"] for m in self.sent]


@dataclass
class FakePanes:
    entries: list[PaneEntry] = field(default_factory=list)
    error: bool = False
    calls: int = 0

    def list_panes(self) -> list[PaneEntry]:
        self.calls += 1
        if self.error:
            raise TmuxError("tmux failed")
        return list(self.entries)

    kills: list[str] = field(default_factory=list)

    def kill_group(self, name: str) -> bool:
        self.kills.append(name)
        return True


@dataclass
class FakeLock:
    value: bool = False

    def locked(self) -> bool:
        return self.value


def entry(
    session: str = "rota-rota",
    window: str = "@0",
    name: str = "main",
    pane: str = "%0",
    pid: int | None = 85456,
    dead: bool = False,
    server_pid: int = 85455,
) -> PaneEntry:
    return PaneEntry(server_pid, session, window, name, pane, pid, dead)


def roadmap_view(*targets: str, seq: int = 3) -> ContractView:
    view = ContractView()
    view.hello(relay_hello())
    view.receive(snap(seq, "status"))
    for target in targets:
        view.receive(snap(seq, "roadmap", target))
    view.receive(end(seq))
    return view


@dataclass
class World:
    workspace: Workspace
    view: ContractView
    panes: FakePanes
    lock: FakeLock
    app: WorkspaceApp


@pytest.fixture
def world(tmp_path: Path) -> World:
    (tmp_path / "ws").mkdir()
    workspace = Workspace.load(tmp_path / "ws" / STATE_FILE, now=lambda: 0.0)
    view = roadmap_view("rota", "sample")
    panes = FakePanes([entry()])
    lock = FakeLock()
    return World(
        workspace, view, panes, lock, WorkspaceApp(workspace, view, panes, lock)
    )


def hello(events: tuple[int, int] | None = None) -> Hello:
    return Hello(major=1, minor=1, features=(), events=events)


def join(
    world: World, conn_gen: int, access: str = "input", **kw: object
) -> FakeClient:
    client = FakeClient(conn_gen, access)
    welcome = world.app.on_hello(client, hello(**kw))  # type: ignore[arg-type]
    assert isinstance(welcome, Welcome)
    for message in welcome.follow:
        client.send(dict(message))
    return client


MAIN = {
    "instance": "i-85455-0-0-85456",
    "target": "rota",
    "label": "main",
    "dead": False,
}


def layout_add(request_id: str = "r1", target: str = "rota") -> dict[str, object]:
    return {
        "type": "layout_change",
        "target": target,
        "base_version": 0,
        "request_id": request_id,
        "changes": [
            {
                "op": "add",
                "kind": "board",
                "ref": {"target": target},
                "x": 0,
                "y": 0,
                "w": 640,
                "h": 480,
            }
        ],
    }


# --- constants and build ---------------------------------------------------------


def test_the_poll_interval_is_one_second() -> None:
    assert app_module.TERMINAL_POLL == 1.0


def test_build_puts_the_pieces_together(tmp_path: Path) -> None:
    config = AppConfig(
        tmux=Path("/opt/local/bin/tmux"),
        tmux_socket=Path("/Users/u/.rota/tmux/workspace.sock"),
        relay_socket=Path("/Users/u/.rota/relay/relay.sock"),
        state_dir=tmp_path,
    )
    app, view = app_module.build(config)
    assert isinstance(app, WorkspaceApp)
    assert isinstance(view, ContractView)
    assert (tmp_path / STATE_FILE).is_file()


def test_build_lists_panes_on_the_configured_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[tuple[Path, Path]] = []
    locks: list[Path] = []

    class Tmux:
        def __init__(self, path: Path, socket: Path) -> None:
            made.append((path, socket))

        def list_panes(self) -> list[PaneEntry]:
            return [entry()]

    class Lock:
        def __init__(self, path: Path) -> None:
            locks.append(path)

        def locked(self) -> bool:
            return True

    monkeypatch.setattr(tmux, "Tmux", Tmux)
    monkeypatch.setattr(input, "InputLock", Lock)
    config = AppConfig(
        tmux=Path("/opt/local/bin/tmux"),
        tmux_socket=Path("/Users/u/.rota/tmux/workspace.sock"),
        relay_socket=Path("/Users/u/.rota/relay/relay.sock"),
        state_dir=tmp_path,
    )
    app, view = app_module.build(config)
    assert made == [(config.tmux, config.tmux_socket)]
    assert locks == [tmp_path / input.LOCK_NAME]
    view.hello(relay_hello())
    view.receive(snap(1, "roadmap", "rota"))
    view.receive(end(1))
    app.tick()
    assert app.terminals() == {"rota": [MAIN]}
    client = FakeClient(1)
    welcome = app.on_hello(client, hello())  # type: ignore[arg-type]
    assert welcome.input_locked is True


# --- hello -------------------------------------------------------------------------


def test_hello_without_events_sends_the_snapshot_with_terminals_then_the_contract(
    world: World,
) -> None:
    client = FakeClient(1)
    welcome = world.app.on_hello(client, hello())  # type: ignore[arg-type]
    assert welcome.input_locked is False
    assert welcome.events == {
        "stream_gen": world.workspace.stream_gen,
        "mode": "snapshot",
        "from_seq": world.workspace.seq,
    }
    [snapshot, contract_snapshot] = welcome.follow
    assert snapshot["type"] == "snapshot"
    assert snapshot["terminals"] == {"rota": [MAIN]}
    assert snapshot["canvases"] == {}
    expected = world.view.state()
    assert contract_snapshot == {
        "type": "contract_snapshot",
        "connected": expected["connected"],
        "stale_since": expected["stale_since"],
        "disabled": expected["disabled"],
        "items": expected["items"],
        "events": expected["events"],
        "cursor": expected["cursor"],
    }
    for message in welcome.follow:
        SERVER.validate(message)


def test_hello_lists_the_terminals_first(world: World) -> None:
    join(world, 1)
    assert world.panes.calls == 1
    # The first listing recorded an event for the new target list.
    assert world.workspace.seq == 1


def test_hello_with_events_replays_what_was_missed(world: World) -> None:
    first = join(world, 1)
    gen, seq = world.workspace.stream_gen, world.workspace.seq
    world.app.on_message(first, layout_add())  # type: ignore[arg-type]
    second = FakeClient(2)
    welcome = world.app.on_hello(second, hello(events=(gen, seq)))  # type: ignore[arg-type]
    assert welcome.events["mode"] == "replay"
    [event, contract_snapshot] = welcome.follow
    assert event["type"] == "event" and event["kind"] == "layout"
    assert contract_snapshot["type"] == "contract_snapshot"


def test_hello_reports_the_input_lock(world: World) -> None:
    world.lock.value = True
    world.app.check_lock()
    welcome = world.app.on_hello(FakeClient(1), hello())  # type: ignore[arg-type]
    assert welcome.input_locked is True
    assert welcome.follow[0]["input_locked"] is True


def test_snapshot_request_sends_the_snapshot_to_that_client_only(world: World) -> None:
    first = join(world, 1)
    second = join(world, 2)
    first.sent.clear()
    second.sent.clear()
    world.panes.entries.append(entry(window="@1", name="log", pane="%1", pid=9))
    world.app.on_message(first, {"type": "snapshot_request"})  # type: ignore[arg-type]
    snapshots = [m for m in first.sent if m["type"] == "snapshot"]
    assert len(snapshots) == 1
    assert [t["label"] for t in snapshots[0]["terminals"]["rota"]] == ["main", "log"]
    # The new terminal is also an event for everyone, before the snapshot.
    assert second.types() == ["event"]
    assert first.types() == ["event", "snapshot"]
    assert snapshots[0]["seq"] == world.workspace.seq


# --- layout ------------------------------------------------------------------------


def test_a_layout_change_answers_the_sender_and_broadcasts_the_event(
    world: World,
) -> None:
    first = join(world, 1)
    second = join(world, 2, access="view")
    first.sent.clear()
    second.sent.clear()
    world.app.on_message(first, layout_add())  # type: ignore[arg-type]
    assert first.types() == ["layout_result", "event"]
    assert first.sent[0]["result"] == "applied"
    assert second.types() == ["event"]
    assert second.sent[0] == first.sent[1]


def test_a_view_only_device_cannot_change_the_layout(world: World) -> None:
    viewer = join(world, 1, access="view")
    other = join(world, 2)
    viewer.sent.clear()
    other.sent.clear()
    world.app.on_message(viewer, layout_add())  # type: ignore[arg-type]
    assert viewer.types() == ["layout_result"]
    assert viewer.sent[0]["result"] == "rejected"
    assert viewer.sent[0]["code"] == "view_only"
    assert other.sent == []


def test_a_failed_save_sends_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = join(world, 1)
    second = join(world, 2)
    first.sent.clear()
    second.sent.clear()

    def fail(*args: object, **kwargs: object) -> object:
        raise state.SaveError("disk full")

    monkeypatch.setattr(world.workspace, "apply", fail)
    world.app.on_message(first, layout_add())  # type: ignore[arg-type]
    assert first.sent == []
    assert second.sent == []


@pytest.mark.parametrize(
    "message",
    [
        {"type": "term_open", "instance": "i-1"},
        {"type": "term_ack"},
        {"type": "term_input"},
        {"type": "term_resize"},
        {"type": "term_take"},
        {"type": "term_close"},
    ],
)
def test_malformed_terminal_messages_are_bad_messages(
    world: World, message: dict[str, object]
) -> None:
    client = join(world, 1)
    other = join(world, 2)
    client.sent.clear()
    other.sent.clear()
    world.app.on_message(client, message)  # type: ignore[arg-type]
    assert client.types() == ["error"]
    assert client.sent[0]["code"] == "bad_message"
    assert other.sent == []


def test_a_closed_client_gets_no_broadcast(world: World) -> None:
    first = join(world, 1)
    second = join(world, 2)
    world.app.on_close(second)  # type: ignore[arg-type]
    second.sent.clear()
    world.app.on_message(first, layout_add())  # type: ignore[arg-type]
    assert second.sent == []


def test_an_ended_client_gets_no_broadcast(world: World) -> None:
    first = join(world, 1)
    second = join(world, 2)
    second.ended = True
    second.sent.clear()
    world.app.on_message(first, layout_add())  # type: ignore[arg-type]
    assert second.sent == []


# --- terminals ---------------------------------------------------------------------


def test_terminals_start_empty(tmp_path: Path) -> None:
    app = WorkspaceApp(
        Workspace.load(tmp_path / STATE_FILE, now=lambda: 0.0),
        roadmap_view("rota"),
        FakePanes([entry()]),
        FakeLock(),
    )
    assert app.terminals() == {}


def test_only_sessions_of_listed_targets_are_terminals(world: World) -> None:
    world.panes.entries = [
        entry(session="other", window="@5", pane="%5", pid=1),
        entry(),
        entry(session="rota-sample", window="@2", name="w", pane="%2", pid=7),
        entry(session="rota-unknown", window="@3", pane="%3", pid=8),
        entry(session="rota", window="@4", pane="%4", pid=9),
    ]
    world.app.refresh_terminals()
    assert world.app.terminals() == {
        "rota": [MAIN],
        "sample": [
            {
                "instance": "i-85455-2-2-7",
                "target": "sample",
                "label": "w",
                "dead": False,
            }
        ],
    }


def test_a_target_list_comes_from_the_roadmap_items(world: World) -> None:
    world.panes.entries = [entry(session="rota-later", pid=3)]
    world.app.refresh_terminals()
    assert world.app.terminals() == {}
    world.view.receive(upd(4, "roadmap", "later"))
    world.app.on_contract([Change("roadmap", "later", {"ok": True})])
    assert world.app.terminals() == {
        "later": [
            {
                "instance": "i-85455-0-0-3",
                "target": "later",
                "label": "main",
                "dead": False,
            }
        ]
    }


def test_a_dead_pane_keeps_the_instance_it_had_alive(world: World) -> None:
    world.app.refresh_terminals()
    world.panes.entries = [entry(pid=None, dead=True)]
    world.app.refresh_terminals()
    assert world.app.terminals() == {"rota": [{**MAIN, "dead": True}]}


def test_a_dead_pane_never_seen_alive_gets_an_ended_instance(world: World) -> None:
    world.panes.entries = [entry(window="@7", pane="%9", pid=None, dead=True)]
    world.app.refresh_terminals()
    assert world.app.terminals() == {
        "rota": [
            {
                "instance": "i-85455-7-9-ended",
                "target": "rota",
                "label": "main",
                "dead": True,
            }
        ]
    }


def test_a_dead_pane_that_reports_its_pid_keeps_the_same_instance(
    world: World,
) -> None:
    world.app.refresh_terminals()
    world.panes.entries = [entry(dead=True)]
    world.app.refresh_terminals()
    assert world.app.terminals()["rota"][0]["instance"] == MAIN["instance"]


def test_a_pane_gone_from_the_listing_is_forgotten(world: World) -> None:
    log = entry(window="@5", name="log", pane="%5", pid=4242)
    world.panes.entries = [entry(), log]
    world.app.refresh_terminals()
    world.panes.entries = [log]
    world.app.refresh_terminals()
    assert world.app._alive == {(85455, "@5", "%5"): "i-85455-5-5-4242"}
    world.panes.entries = []
    world.app.refresh_terminals()
    assert world.app._alive == {}


def test_a_failed_listing_forgets_no_pane(world: World) -> None:
    world.app.refresh_terminals()
    world.panes.error = True
    world.app.refresh_terminals()
    assert world.app._alive == {(85455, "@0", "%0"): MAIN["instance"]}
    world.panes.error = False
    world.panes.entries = [entry(pid=None, dead=True)]
    world.app.refresh_terminals()
    assert world.app.terminals() == {"rota": [{**MAIN, "dead": True}]}


def test_a_respawned_pane_is_a_new_instance(world: World) -> None:
    world.app.refresh_terminals()
    world.panes.entries = [entry(pid=99999)]
    world.app.refresh_terminals()
    assert world.app.terminals()["rota"][0]["instance"] == "i-85455-0-0-99999"


def test_a_change_broadcasts_one_terminals_event_per_target(world: World) -> None:
    client = join(world, 1)
    client.sent.clear()
    seq = world.workspace.seq
    world.panes.entries = [
        entry(),
        entry(window="@1", name="log", pane="%1", pid=5),
        entry(session="rota-sample", window="@2", pane="%2", pid=6),
    ]
    world.app.refresh_terminals()
    events = client.sent
    assert [(e["kind"], e["target"]) for e in events] == [
        ("terminals", "rota"),
        ("terminals", "sample"),
    ]
    assert [e["seq"] for e in events] == [seq + 1, seq + 2]
    assert events[0]["terminals"] == world.app.terminals()["rota"]


def test_no_change_sends_nothing(world: World) -> None:
    client = join(world, 1)
    client.sent.clear()
    seq = world.workspace.seq
    world.app.refresh_terminals()
    world.app.tick()
    assert client.sent == []
    assert world.workspace.seq == seq


def test_a_target_whose_terminals_went_away_gets_an_empty_list_once(
    world: World,
) -> None:
    client = join(world, 1)
    client.sent.clear()
    world.panes.entries = []
    world.app.refresh_terminals()
    world.app.refresh_terminals()
    assert [(e["kind"], e["target"], e["terminals"]) for e in client.sent] == [
        ("terminals", "rota", [])
    ]
    assert world.app.terminals() == {}


def test_a_failed_listing_keeps_the_last_list(world: World) -> None:
    client = join(world, 1)
    client.sent.clear()
    seq = world.workspace.seq
    world.panes.error = True
    world.app.refresh_terminals()
    assert world.app.terminals() == {"rota": [MAIN]}
    assert client.sent == []
    assert world.workspace.seq == seq


def test_terminals_events_are_replayed_on_resume(world: World) -> None:
    gen = world.workspace.stream_gen
    join(world, 1)
    seq = world.workspace.seq
    world.panes.entries = []
    world.app.refresh_terminals()
    welcome = world.app.on_hello(FakeClient(2), hello(events=(gen, seq)))  # type: ignore[arg-type]
    assert welcome.events["mode"] == "replay"
    assert welcome.follow[0]["kind"] == "terminals"


def test_record_terminals_numbers_and_keeps_without_writing(
    tmp_path: Path,
) -> None:
    path = tmp_path / STATE_FILE
    workspace = Workspace.load(path, now=lambda: 0.0)
    before = path.read_bytes()
    items = [dict(MAIN)]
    event = workspace.record_terminals("rota", items)
    SERVER.validate(event)
    assert event == {
        "type": "event",
        "stream_gen": workspace.stream_gen,
        "seq": 1,
        "kind": "terminals",
        "target": "rota",
        "terminals": [MAIN],
    }
    items[0]["label"] = "changed"
    _, follow = workspace.resume((workspace.stream_gen, 0))
    assert follow == [event]
    assert path.read_bytes() == before


# --- input lock and contract --------------------------------------------------------


def test_the_lock_change_is_broadcast_once(world: World) -> None:
    client = join(world, 1)
    client.sent.clear()
    world.lock.value = True
    world.app.check_lock()
    world.app.check_lock()
    assert [(m["kind"], m["input_locked"]) for m in client.sent] == [
        ("input_lock", True)
    ]
    world.lock.value = False
    world.app.tick()
    assert client.sent[-1]["kind"] == "input_lock"
    assert client.sent[-1]["input_locked"] is False


def test_tick_lists_then_checks_the_lock(world: World) -> None:
    client = join(world, 1)
    client.sent.clear()
    world.panes.entries = []
    world.lock.value = True
    world.app.tick()
    assert [m["kind"] for m in client.sent] == ["terminals", "input_lock"]


def test_contract_changes_are_broadcast(world: World) -> None:
    first = join(world, 1)
    second = join(world, 2)
    first.sent.clear()
    second.sent.clear()
    changes = [
        Change("status", None, {"ok": True}),
        Change("connection", None, {"connected": False, "stale_since": "x"}),
    ]
    world.app.on_contract(changes)
    expected = {
        "type": "contract",
        "changes": [
            {"kind": "status", "key": None, "data": {"ok": True}},
            {
                "kind": "connection",
                "key": None,
                "data": {"connected": False, "stale_since": "x"},
            },
        ],
    }
    assert first.sent == [expected]
    assert second.sent == [expected]


def test_no_contract_changes_send_nothing(world: World) -> None:
    client = join(world, 1)
    client.sent.clear()
    world.app.on_contract([])
    assert client.sent == []


def test_a_roadmap_change_refreshes_the_terminals(world: World) -> None:
    join(world, 1)
    calls = world.panes.calls
    world.app.on_contract([Change("status", None, {})])
    assert world.panes.calls == calls
    world.app.on_contract([Change("roadmap", "rota", {})])
    assert world.panes.calls == calls + 1


# --- run --------------------------------------------------------------------------


def test_run_ticks_at_once_and_then_every_interval(world: World) -> None:
    ticks: list[float] = []

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        original = world.app.tick

        def tick() -> None:
            ticks.append(loop.time())
            original()
            if len(ticks) == 3:
                stop.set()

        world.app.tick = tick  # type: ignore[method-assign]
        async with asyncio.timeout(TIMEOUT):
            await world.app.run(stop, every=0.01)

    asyncio.run(scenario())
    assert len(ticks) == 3


def test_run_returns_when_stop_is_set(world: World) -> None:
    async def scenario() -> None:
        stop = asyncio.Event()
        stop.set()
        async with asyncio.timeout(TIMEOUT):
            await world.app.run(stop, every=60.0)

    asyncio.run(scenario())
