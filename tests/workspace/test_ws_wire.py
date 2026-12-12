"""The terminal side of the workspace application (m-ws-wire, technical design 4.15).

A real state.Workspace, a real ContractView and a real terminal.Session inside
a fake pane terminal; the tmux listing, the tmux host and the connections are
fakes. Every JSON message the application sends is checked against the
protocol schema.
"""

import asyncio
import base64
import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from rota.workspace import app as app_module
from rota.workspace import input as winput
from rota.workspace import terminal, tmux
from rota.workspace.app import TmuxHost, WorkspaceApp
from rota.workspace.server import Hello
from rota.workspace.state import STATE_FILE, Workspace
from rota.workspace.terminal import PaneTerminal, Send, Session, decode_frame
from rota.workspace.tmux import TmuxError, TmuxSetupError
from test_ws_app import SERVER, FakeLock, FakePanes, entry, roadmap_view

MAIN = "i-85455-0-0-85456"
LOG = "i-85455-1-1-85470"
ENDED_AT = "2026-12-10T13:00:00Z"


# --- fakes ----------------------------------------------------------------------------


@dataclass
class WireClient:
    conn_gen: int
    access: str = "input"
    sent: list[dict[str, object]] = field(default_factory=list)
    frames: list[tuple[dict[str, object], bytes]] = field(default_factory=list)
    ended: bool = False

    @property
    def device(self) -> object:
        from rota.workspace import auth

        return auth.Device(f"node{self.conn_gen}", f"dev{self.conn_gen}", self.access)  # type: ignore[arg-type]

    def send(self, message: dict[str, object]) -> None:
        SERVER.validate(message)
        self.sent.append(message)

    def send_binary(self, data: bytes) -> None:
        self.frames.append(decode_frame(data))

    def of(self, kind: str) -> list[dict[str, object]]:
        return [m for m in self.sent if m["type"] == kind]

    def errors(self) -> list[object]:
        return [m["code"] for m in self.of("error")]


@dataclass
class Host:
    """The tmux host: which pane id gives which instance, and what fails."""

    instances: dict[str, str] = field(default_factory=lambda: {"%0": MAIN, "%1": LOG})
    verify_error: Exception | None = None
    start_error: Exception | None = None
    write_error: Exception | None = None
    dead: bool = False
    max_subscribers: int = 16
    verifies: int = 0
    made: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)
    writes: list[bytes] = field(default_factory=list)
    resizes: list[tuple[int, int]] = field(default_factory=list)
    ticks: int = 0
    end_on_tick: bool = False
    panes: dict[str, Pane] = field(default_factory=dict)

    def verify(self) -> None:
        self.verifies += 1
        if self.verify_error is not None:
            raise self.verify_error

    def terminal(
        self,
        pane_id: str,
        *,
        send: object,
        access: terminal.Access,
    ) -> Pane:
        self.made.append(pane_id)
        pane = Pane(self, pane_id, send, access)  # type: ignore[arg-type]
        self.panes[pane_id] = pane
        return pane


class Pane:
    def __init__(self, host: Host, pane_id: str, send, access) -> None:  # type: ignore[no-untyped-def]
        self.host = host
        self.pane_id = pane_id
        self.send = send
        self.access = access
        self._session: Session | None = None

    @property
    def session(self) -> Session:
        assert self._session is not None
        return self._session

    @property
    def group(self) -> str:
        return "ws-p" + self.pane_id[1:]

    def _emit(self, sends: list[Send]) -> None:
        if sends:
            self.send(sends)

    def start(self) -> Session:
        if self.host.start_error is not None:
            raise self.host.start_error
        self._session = Session(
            self.host.instances[self.pane_id],
            cols=80,
            rows=24,
            access=self.access,
            wall_ms=lambda: 1000,
            monotonic=lambda: 0.0,
            max_subscribers=self.host.max_subscribers,
        )
        if self.host.dead:
            self._session.end(ENDED_AT)
        return self._session

    def open(self, key: object, panel_id: str, resume: object) -> None:
        self._emit(self.session.open(key, panel_id, resume))  # type: ignore[arg-type]

    def ack(self, key: object, out_gen: int, applied: int) -> None:
        self._emit(self.session.ack(key, out_gen, applied))  # type: ignore[arg-type]

    def close(self, key: object) -> None:
        self.session.close(key)  # type: ignore[arg-type]

    def resize(self, cols: int, rows: int) -> None:
        self.host.resizes.append((cols, rows))
        self._emit(self.session.resize(cols, rows))

    def write(self, data: bytes) -> int:
        if self.host.write_error is not None:
            raise self.host.write_error
        self.host.writes.append(data)
        return len(data)

    def tick(self) -> None:
        self.host.ticks += 1
        if self.host.end_on_tick:
            self._emit(self.session.end(ENDED_AT))

    def stop(self) -> None:
        self.host.stopped.append(self.pane_id)

    def feed(self, data: bytes) -> None:
        self._emit(self.session.feed(data))


@dataclass
class Wire:
    app: WorkspaceApp
    host: Host
    panes: FakePanes
    lock: FakeLock
    audit_dir: Path


@pytest.fixture
def wire(tmp_path: Path) -> Wire:
    (tmp_path / "ws").mkdir()
    workspace = Workspace.load(tmp_path / "ws" / STATE_FILE, now=lambda: 0.0)
    panes = FakePanes([entry(), entry(window="@1", name="log", pane="%1", pid=85470)])
    lock = FakeLock()
    host = Host()
    audit_dir = tmp_path / "ws" / winput.AUDIT_DIR
    app = WorkspaceApp(
        workspace,
        roadmap_view("rota"),
        panes,
        lock,
        host=host,
        audit=winput.AuditLog(audit_dir),
    )
    return Wire(app, host, panes, lock, audit_dir)


def join(wire: Wire, conn_gen: int, access: str = "input") -> WireClient:
    client = WireClient(conn_gen, access)
    wire.app.on_hello(client, Hello(major=1, minor=1, features=(), events=None))  # type: ignore[arg-type]
    return client


def say(wire: Wire, client: WireClient, message: dict[str, object]) -> None:
    wire.app.on_message(client, message)  # type: ignore[arg-type]


def open_(
    instance: str = MAIN, panel: str = "p-1", **extra: object
) -> dict[str, object]:
    return {"type": "term_open", "panel_id": panel, "instance": instance, **extra}


def take(instance: str = MAIN, request_id: str = "r1") -> dict[str, object]:
    return {"type": "term_take", "instance": instance, "request_id": request_id}


def key_input(seq: int, data: bytes = b"ls", owner_gen: int = 1) -> dict[str, object]:
    return {
        "type": "term_input",
        "instance": MAIN,
        "owner_gen": owner_gen,
        "seq": seq,
        "data": base64.b64encode(data).decode(),
    }


def resize(seq: int, cols: int = 100, rows: int = 30) -> dict[str, object]:
    return {
        "type": "term_resize",
        "instance": MAIN,
        "owner_gen": 1,
        "seq": seq,
        "cols": cols,
        "rows": rows,
    }


def ready(wire: Wire, *clients: WireClient) -> None:
    """Open MAIN on each client, give it output and end every resync."""
    for client in clients:
        say(wire, client, open_())
    wire.host.panes["%0"].feed(b"hello")
    for client in clients:
        say(
            wire,
            client,
            {"type": "term_ack", "instance": MAIN, "out_gen": 1000, "applied": 5},
        )


@pytest.fixture
def seeds_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal, "SEED_INPUT_ACCEPTED", True)


# --- opening --------------------------------------------------------------------------


def test_an_instance_not_in_the_list_is_unknown(wire: Wire) -> None:
    client = join(wire, 1)
    client.sent.clear()
    say(wire, client, open_("i-1-2-3-4"))
    assert client.errors() == ["instance_unknown"]
    assert wire.host.verifies == 0
    assert wire.host.made == []
    assert wire.app.open_instances() == []


def test_open_lists_the_terminals_first(wire: Wire) -> None:
    client = join(wire, 1)
    wire.panes.entries.append(entry(window="@2", name="new", pane="%2", pid=7))
    wire.host.instances["%2"] = "i-85455-2-2-7"
    say(wire, client, open_("i-85455-2-2-7"))
    assert client.errors() == []
    assert wire.host.made == ["%2"]


def test_open_verifies_attaches_and_answers(wire: Wire) -> None:
    client = join(wire, 1)
    client.sent.clear()
    say(wire, client, open_())
    assert wire.host.verifies == 1
    assert wire.host.made == ["%0"]
    [opened] = client.of("term_opened")
    assert opened["instance"] == MAIN
    assert opened["panel_id"] == "p-1"
    assert opened["mode"] == "seed"
    assert opened["owner"] == {"owner_gen": 0, "holder": "none"}
    assert opened["input"] == {"open": False, "reason": "not_owner"}
    assert wire.app.open_instances() == [MAIN]


def test_a_second_connection_shares_the_terminal(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2, access="view")
    say(wire, first, open_())
    say(wire, second, open_(panel="p-9"))
    assert wire.host.made == ["%0"]
    assert wire.host.verifies == 1
    [opened] = second.of("term_opened")
    assert opened["input"] == {"open": False, "reason": "view_only"}


def test_a_second_instance_on_the_same_tmux_server_is_not_verified_again(
    wire: Wire,
) -> None:
    client = join(wire, 1)
    say(wire, client, open_())
    say(wire, client, open_(LOG, panel="p-2"))
    assert wire.host.made == ["%0", "%1"]
    assert wire.host.verifies == 1
    assert wire.app.open_instances() == sorted([MAIN, LOG])


def test_a_new_tmux_server_is_verified_again(wire: Wire) -> None:
    client = join(wire, 1)
    say(wire, client, open_())
    wire.panes.entries = [entry(server_pid=99, window="@0", pane="%5", pid=5)]
    wire.host.instances["%5"] = "i-99-0-5-5"
    say(wire, client, open_("i-99-0-5-5", panel="p-2"))
    assert wire.host.verifies == 2


def test_a_failed_verify_opens_nothing_and_is_tried_again(wire: Wire) -> None:
    client = join(wire, 1)
    client.sent.clear()
    wire.host.verify_error = TmuxSetupError("tmux list-keys listed keys")
    say(wire, client, open_())
    assert client.errors() == ["terminal_unavailable"]
    assert wire.host.made == []
    assert client.of("term_opened") == []
    wire.host.verify_error = None
    say(wire, client, open_())
    assert wire.host.verifies == 2
    assert len(client.of("term_opened")) == 1


@pytest.mark.parametrize("error", [TmuxError("tmux display-message exited 1"), None])
def test_a_pane_that_cannot_start_as_listed_is_unavailable(
    wire: Wire, error: Exception | None
) -> None:
    client = join(wire, 1)
    client.sent.clear()
    if error is None:
        wire.host.instances["%0"] = "i-85455-0-0-99999"  # replaced in between
    else:
        wire.host.start_error = error
    say(wire, client, open_())
    assert client.errors() == ["terminal_unavailable"]
    assert wire.host.stopped == ["%0"]
    assert wire.app.open_instances() == []
    say(wire, client, {"type": "term_close", "instance": MAIN})
    assert client.errors() == ["terminal_unavailable", "instance_unknown"]


def test_without_a_host_nothing_opens(tmp_path: Path) -> None:
    app = WorkspaceApp(
        Workspace.load(tmp_path / STATE_FILE, now=lambda: 0.0),
        roadmap_view("rota"),
        FakePanes([entry()]),
        FakeLock(),
    )
    client = WireClient(1)
    app.on_hello(client, Hello(major=1, minor=1, features=(), events=None))  # type: ignore[arg-type]
    app.on_message(client, open_())  # type: ignore[arg-type]
    assert client.errors() == ["terminal_unavailable"]


@pytest.mark.usefixtures("seeds_accepted")
def test_a_host_without_an_audit_log_keeps_input_closed(tmp_path: Path) -> None:
    host = Host()
    app = WorkspaceApp(
        Workspace.load(tmp_path / STATE_FILE, now=lambda: 0.0),
        roadmap_view("rota"),
        FakePanes([entry()]),
        FakeLock(),
        host=host,
    )
    wire = Wire(app, host, app._panes, FakeLock(), tmp_path / "none")  # type: ignore[arg-type]
    client = join(wire, 1)
    ready(wire, client)
    [status] = [m for m in client.of("term_status") if "input" in m][-1:]
    assert status["input"] == {"open": False, "reason": "input_locked"}
    say(wire, client, take())
    say(wire, client, key_input(1))
    assert client.of("input_result")[-1]["code"] == "input_locked"
    assert host.writes == []


def test_the_session_limit_refuses_one_more_instance(
    wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(terminal, "MAX_SESSIONS", 1)
    client = join(wire, 1)
    say(wire, client, open_())
    say(wire, client, open_(LOG, panel="p-2"))
    assert client.errors() == ["terminal_unavailable"]
    assert wire.host.made == ["%0"]
    # The open instance itself still takes another connection.
    other = join(wire, 2)
    say(wire, other, open_())
    assert other.errors() == []


def test_a_full_session_refuses_the_connection_and_forgets_it(wire: Wire) -> None:
    wire.host.max_subscribers = 1
    first = join(wire, 1)
    second = join(wire, 2)
    say(wire, first, open_())
    say(wire, second, open_())
    assert second.errors() == ["terminal_unavailable"]
    say(wire, second, take())
    assert second.errors() == ["terminal_unavailable", "instance_unknown"]
    assert wire.app.open_instances() == [MAIN]


def test_a_full_new_session_is_closed_again(wire: Wire) -> None:
    wire.host.max_subscribers = 0
    client = join(wire, 1)
    say(wire, client, open_())
    assert client.errors() == ["terminal_unavailable"]
    assert wire.host.stopped == ["%0"]
    assert wire.app.open_instances() == []


def test_an_ended_pane_opens_read_only(wire: Wire) -> None:
    wire.host.dead = True
    client = join(wire, 1)
    say(wire, client, open_())
    [opened] = client.of("term_opened")
    assert opened["alive"] is False
    assert opened["input"] == {"open": False, "reason": "instance_ended"}
    say(wire, client, take())
    [status] = client.of("term_status")
    assert status["owner"]["holder"] == "none"  # type: ignore[index]
    assert status["request_id"] == "r1"


# --- output ---------------------------------------------------------------------------


def test_output_goes_as_binary_frames_to_the_subscribers(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2)
    say(wire, first, open_())
    say(wire, second, open_())
    wire.host.panes["%0"].feed(b"hello")
    for client in (first, second):
        [(header, payload)] = client.frames
        assert header == {"instance": MAIN, "out_gen": 1000, "offset": 0}
        assert payload == b"hello"


def test_an_ack_ends_the_resync_of_that_connection(wire: Wire) -> None:
    client = join(wire, 1)
    say(wire, client, open_())
    wire.host.panes["%0"].feed(b"hello")
    client.sent.clear()
    say(
        wire,
        client,
        {"type": "term_ack", "instance": MAIN, "out_gen": 1000, "applied": 5},
    )
    assert [m["type"] for m in client.sent] == ["term_status"]


def test_an_ended_connection_gets_nothing(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2)
    say(wire, first, open_())
    say(wire, second, open_())
    second.ended = True
    second.sent.clear()
    wire.host.panes["%0"].feed(b"hello")
    say(wire, first, take())
    assert second.frames == []
    assert second.sent == []


# --- messages -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        open_(extra=1),
        {"type": "term_open", "instance": MAIN},
        open_("-bad"),
        open_(panel="p 1"),
        open_(resume={"out_gen": 1000}),
        open_(resume={"out_gen": 1000, "cursor": 0, "x": 1}),
        open_(resume={"out_gen": 0, "cursor": 0}),
        open_(resume={"out_gen": 1000, "cursor": -1}),
        open_(resume={"out_gen": True, "cursor": 0}),
        open_(resume=[1000, 0]),
        {"type": "term_ack", "instance": MAIN, "out_gen": 1000},
        {"type": "term_ack", "instance": MAIN, "out_gen": 1000, "applied": -1},
        {"type": "term_ack", "instance": MAIN, "out_gen": 0, "applied": 1},
        {"type": "term_ack", "instance": MAIN, "out_gen": 1000, "applied": False},
        {"type": "term_ack", "instance": MAIN, "out_gen": 1000, "applied": 1, "x": 1},
        {"type": "term_take", "instance": MAIN},
        {"type": "term_take", "instance": MAIN, "request_id": "r 1"},
        {"type": "term_take", "instance": MAIN, "request_id": "r" * 65},
        {"type": "term_close", "instance": MAIN, "x": 1},
        {"type": "term_close", "instance": 7},
        {**key_input(1), "x": 1},
        {**key_input(1), "data": "not base64!"},
        {k: v for k, v in key_input(1).items() if k != "seq"},
        {**resize(1), "cols": "80"},
        {k: v for k, v in resize(1).items() if k != "rows"},
    ],
)
def test_a_malformed_terminal_message_is_a_bad_message(
    wire: Wire, message: dict[str, object]
) -> None:
    client = join(wire, 1)
    say(wire, client, open_())
    client.sent.clear()
    say(wire, client, message)
    assert client.errors() == ["bad_message"]
    assert wire.host.writes == []
    assert wire.host.resizes == []


@pytest.mark.parametrize(
    "message",
    [
        {"type": "term_ack", "instance": MAIN, "out_gen": 1000, "applied": 0},
        key_input(1),
        resize(1),
        take(),
        {"type": "term_close", "instance": MAIN},
    ],
)
def test_a_message_for_an_instance_not_opened_here_is_unknown(
    wire: Wire, message: dict[str, object]
) -> None:
    opener = join(wire, 1)
    say(wire, opener, open_())
    client = join(wire, 2)
    client.sent.clear()
    say(wire, client, message)
    assert client.errors() == ["instance_unknown"]
    assert wire.host.writes == []


# --- ownership and input --------------------------------------------------------------


def test_take_tells_every_subscriber_and_answers_the_request(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2)
    ready(wire, first, second)
    first.sent.clear()
    second.sent.clear()
    say(wire, first, take(request_id="t-1"))
    [mine] = first.of("term_status")
    [theirs] = second.of("term_status")
    assert mine["owner"] == {"owner_gen": 1, "holder": "you"}
    assert mine["request_id"] == "t-1"
    assert theirs["owner"] == {"owner_gen": 1, "holder": "other", "device": "dev1"}
    assert "request_id" not in theirs


def test_a_refused_take_answers_only_the_requester(wire: Wire) -> None:
    first = join(wire, 1, access="view")
    second = join(wire, 2)
    ready(wire, first, second)
    first.sent.clear()
    second.sent.clear()
    say(wire, first, take(request_id="t-2"))
    [status] = first.of("term_status")
    assert status["request_id"] == "t-2"
    assert status["owner"] == {"owner_gen": 0, "holder": "none"}
    assert status["input"] == {"open": False, "reason": "view_only"}
    assert second.sent == []


def test_input_stays_closed_while_seeds_are_not_accepted(wire: Wire) -> None:
    client = join(wire, 1)
    ready(wire, client)
    say(wire, client, take())
    client.sent.clear()
    say(wire, client, key_input(1))
    [result] = client.of("input_result")
    assert result["result"] == "rejected"
    assert result["code"] == "unsupported_terminal_state"
    assert wire.host.writes == []


@pytest.mark.usefixtures("seeds_accepted")
def test_the_owner_input_is_written_once_and_audited(wire: Wire) -> None:
    client = join(wire, 1)
    ready(wire, client)
    say(wire, client, take())
    client.sent.clear()
    say(wire, client, key_input(1, b"ls\r"))
    say(wire, client, key_input(1, b"ls\r"))
    assert [(r["result"], r.get("code")) for r in client.of("input_result")] == [
        ("applied", None),
        ("rejected", "seq_duplicate"),
    ]
    assert wire.host.writes == [b"ls\r"]
    lines = [
        json.loads(line)
        for path in sorted(wire.audit_dir.iterdir())
        for line in path.read_text().splitlines()
    ]
    assert [(e["kind"], e["result"], e["bytes"], e["device"]) for e in lines] == [
        ("input", "applied", 3, "dev1"),
        ("input", "rejected", 3, "dev1"),
    ]
    assert all(e["window_id"] == "@0" for e in lines)


@pytest.mark.usefixtures("seeds_accepted")
def test_a_failed_write_is_unknown(wire: Wire) -> None:
    client = join(wire, 1)
    ready(wire, client)
    say(wire, client, take())
    client.sent.clear()
    wire.host.write_error = OSError("no client attached")
    say(wire, client, key_input(1))
    [result] = client.of("input_result")
    assert result["result"] == "unknown"


@pytest.mark.usefixtures("seeds_accepted")
def test_a_non_owner_input_is_rejected(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2)
    ready(wire, first, second)
    say(wire, first, take())
    second.sent.clear()
    say(wire, second, key_input(1))
    [result] = second.of("input_result")
    assert (result["result"], result["code"]) == ("rejected", "not_owner")
    assert wire.host.writes == []


@pytest.mark.usefixtures("seeds_accepted")
def test_the_owner_resize_reaches_the_terminal(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2)
    ready(wire, first, second)
    say(wire, first, take())
    second.sent.clear()
    say(wire, first, resize(1, 120, 40))
    assert wire.host.resizes == [(120, 40)]
    assert first.of("input_result")[-1]["result"] == "applied"
    [status] = second.of("term_status")
    assert (status["cols"], status["rows"]) == (120, 40)


@pytest.mark.usefixtures("seeds_accepted")
def test_an_audit_failure_closes_input_everywhere(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2)
    ready(wire, first, second)
    say(wire, first, take())
    wire.audit_dir.parent.mkdir(parents=True, exist_ok=True)
    wire.audit_dir.write_text("not a directory")
    first.sent.clear()
    second.sent.clear()
    say(wire, first, key_input(1))
    assert first.of("input_result")[0]["result"] == "applied"
    for client in (first, second):
        [status] = client.of("term_status")
        assert status["input"] == {"open": False, "reason": "input_locked"}
    say(wire, first, key_input(2))
    assert first.of("input_result")[-1]["code"] == "input_locked"
    assert wire.host.writes == [b"ls"]


# --- closing --------------------------------------------------------------------------


def test_closing_the_owner_releases_and_tells_the_rest(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2)
    ready(wire, first, second)
    say(wire, first, take())
    second.sent.clear()
    say(wire, first, {"type": "term_close", "instance": MAIN})
    [status] = second.of("term_status")
    assert status["owner"] == {"owner_gen": 1, "holder": "none"}
    assert wire.host.stopped == []
    say(wire, second, {"type": "term_close", "instance": MAIN})
    assert wire.host.stopped == ["%0"]
    assert wire.app.open_instances() == []


def test_closing_a_viewer_tells_nobody(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2)
    ready(wire, first, second)
    say(wire, first, take())
    first.sent.clear()
    say(wire, second, {"type": "term_close", "instance": MAIN})
    assert first.sent == []


def test_a_closed_instance_opens_a_new_terminal(wire: Wire) -> None:
    client = join(wire, 1)
    say(wire, client, open_())
    say(wire, client, {"type": "term_close", "instance": MAIN})
    say(wire, client, open_())
    assert wire.host.made == ["%0", "%0"]


def test_a_closed_connection_leaves_every_instance(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2)
    say(wire, first, open_())
    say(wire, first, open_(LOG, panel="p-2"))
    say(wire, second, open_())
    say(wire, first, take())
    second.sent.clear()
    wire.app.on_close(first)  # type: ignore[arg-type]
    assert wire.host.stopped == ["%1"]
    assert wire.app.open_instances() == [MAIN]
    [status] = second.of("term_status")
    assert status["owner"]["holder"] == "none"  # type: ignore[index]


# --- the loop -------------------------------------------------------------------------


def test_tick_ticks_every_open_terminal(wire: Wire) -> None:
    client = join(wire, 1)
    say(wire, client, open_())
    say(wire, client, open_(LOG, panel="p-2"))
    wire.app.tick()
    assert wire.host.ticks == 2


@pytest.mark.usefixtures("seeds_accepted")
def test_an_instance_that_ends_on_tick_takes_no_more_input(wire: Wire) -> None:
    client = join(wire, 1)
    ready(wire, client)
    say(wire, client, take())
    wire.host.end_on_tick = True
    client.sent.clear()
    wire.app.tick()
    [status] = client.of("term_status")
    assert status["alive"] is False
    say(wire, client, key_input(1))
    assert client.of("input_result")[-1]["code"] == "instance_ended"
    client.sent.clear()
    say(wire, client, take(request_id="t-9"))
    [answer] = client.of("term_status")
    assert answer["owner"]["owner_gen"] == 1  # type: ignore[index]
    assert wire.host.writes == []


@pytest.mark.usefixtures("seeds_accepted")
def test_a_lock_change_tells_every_subscriber(wire: Wire) -> None:
    first = join(wire, 1)
    second = join(wire, 2, access="view")
    ready(wire, first, second)
    say(wire, first, take())
    first.sent.clear()
    second.sent.clear()
    wire.lock.value = True
    wire.app.check_lock()
    assert [m["type"] for m in first.sent] == ["event", "term_status"]
    assert first.of("term_status")[0]["input"] == {
        "open": False,
        "reason": "input_locked",
    }
    assert second.of("term_status")[0]["input"] == {
        "open": False,
        "reason": "view_only",
    }
    first.sent.clear()
    wire.app.check_lock()
    assert first.sent == []


# --- grouped sessions (m-ws-group, ADR 0059) ------------------------------------------


def group_rows(name: str, *panes: str) -> list[object]:
    # A grouped session lists every window of its group under its own name.
    return [entry(session=name, pane=pane) for pane in panes]


def test_a_leftover_group_without_an_open_instance_is_killed(wire: Wire) -> None:
    wire.panes.entries += group_rows("ws-p0", "%0", "%1")
    wire.app.refresh_terminals()
    assert wire.panes.kills == ["ws-p0"]
    listed = wire.app.terminals()["rota"]
    assert [t["instance"] for t in listed] == [MAIN, LOG]


def test_the_group_of_an_open_instance_is_kept(wire: Wire) -> None:
    say(wire, join(wire, 1), open_())
    wire.panes.entries += group_rows("ws-p0", "%0", "%1")
    wire.app.refresh_terminals()
    assert wire.panes.kills == []


def test_a_group_whose_pane_left_every_rota_session_is_killed(wire: Wire) -> None:
    say(wire, join(wire, 1), open_())
    # The rota-rota session is gone; only the grouped session keeps %0 alive.
    wire.panes.entries = [
        entry(window="@1", name="log", pane="%1", pid=85470),
        *group_rows("ws-p0", "%0", "%1"),
    ]
    wire.app.refresh_terminals()
    assert wire.panes.kills == ["ws-p0"]


def test_only_grouped_session_names_are_swept(wire: Wire) -> None:
    wire.panes.entries += [
        entry(session="other", pane="%5"),
        entry(session="ws-p01", pane="%6"),
        entry(session="ws-x1", pane="%7"),
        entry(session="rota-elsewhere", pane="%8"),
    ]
    wire.app.refresh_terminals()
    assert wire.panes.kills == []


def test_several_groups_are_each_killed_once(wire: Wire) -> None:
    say(wire, join(wire, 1), open_())
    wire.panes.entries += [
        *group_rows("ws-p0", "%0", "%1"),
        *group_rows("ws-p1", "%0", "%1"),
        *group_rows("ws-p9", "%0", "%1"),
    ]
    wire.app.refresh_terminals()
    assert sorted(wire.panes.kills) == ["ws-p1", "ws-p9"]


def test_a_failed_listing_kills_nothing(wire: Wire) -> None:
    wire.panes.entries += group_rows("ws-p0", "%0")
    wire.panes.error = True
    wire.app.refresh_terminals()
    assert wire.panes.kills == []


# --- the tmux host and build ----------------------------------------------------------


def test_the_tmux_host_verifies_and_makes_pane_terminals() -> None:
    calls: list[str] = []

    class Tmux:
        def verify(self) -> None:
            calls.append("verify")

    async def scenario() -> PaneTerminal:
        host = TmuxHost(Tmux())  # type: ignore[arg-type]
        host.verify()
        return host.terminal("%7", send=lambda sends: None, access=terminal.ViewOnly())

    made = asyncio.run(scenario())
    assert calls == ["verify"]
    assert isinstance(made, PaneTerminal)


def test_build_gives_the_app_a_tmux_host_and_an_audit_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts: list[object] = []
    audits: list[Path] = []
    tmuxes: list[object] = []

    class Tmux:
        def __init__(self, path: Path, socket: Path) -> None:
            tmuxes.append(self)

    class Host:
        def __init__(self, given: object) -> None:
            hosts.append(given)

    class Audit:
        def __init__(self, directory: Path) -> None:
            audits.append(directory)

    monkeypatch.setattr(tmux, "Tmux", Tmux)
    monkeypatch.setattr(app_module, "TmuxHost", Host)
    monkeypatch.setattr(winput, "AuditLog", Audit)
    app_module.build(
        app_module.AppConfig(
            tmux=Path("/opt/local/bin/tmux"),
            tmux_socket=Path("/Users/u/.rota/tmux/workspace.sock"),
            relay_socket=Path("/Users/u/.rota/relay/relay.sock"),
            state_dir=tmp_path,
        )
    )
    assert hosts == tmuxes
    assert audits == [tmp_path / winput.AUDIT_DIR]
