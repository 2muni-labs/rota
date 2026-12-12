"""The workspace terminal: frames, generations, cursors, pty source (m-ws-terminal).

Technical design 4.15 (terminal output and reconnection) and
schemas/workspace/protocol.v1.json define the behaviour. No test opens a real
pty or runs tmux: the gate sandbox refuses os.openpty() (measured 2026-12-10).
PtySource gets a pipe in place of the pty and a fake process; PaneTerminal gets
a fake tmux and a fake source.
"""

import asyncio
import errno
import json
import os
import signal
import subprocess
import termios
from collections.abc import Hashable, Iterator
from dataclasses import dataclass, field

import pytest

from rota.workspace import terminal
from rota.workspace.terminal import (
    BATCH_MAX,
    CLOSE_WAIT,
    MAX_PAYLOAD,
    READ_CHUNK,
    TERM,
    FrameError,
    OutputLog,
    PaneTerminal,
    PtySource,
    Send,
    Session,
    SessionFull,
    ViewOnly,
    decode_frame,
    encode_frame,
    instance_id,
)
from rota.workspace.tmux import PaneIdentity, TmuxError
from test_protocol import validator

INSTANCE = "i-4242-3-7-5150"
SERVER = validator("server")
HEADER = validator("output_header")


# --- helpers -------------------------------------------------------------------


def parse(frame: bytes) -> tuple[dict[str, object], bytes]:
    """Decode a frame independently of decode_frame."""
    size = int.from_bytes(frame[:4], "big")
    assert 1 <= size <= 4096
    header = json.loads(frame[4 : 4 + size].decode("utf-8"))
    return header, frame[4 + size :]


def messages(sends: list[Send], key: Hashable | None = None) -> list[dict[str, object]]:
    found = []
    for send in sends:
        if isinstance(send.item, dict) and (key is None or send.key == key):
            SERVER.validate(send.item)
            found.append(send.item)
    return found


def frames(sends: list[Send], key: Hashable) -> list[tuple[dict[str, object], bytes]]:
    found = []
    for send in sends:
        if send.key == key and isinstance(send.item, bytes):
            header, payload = parse(send.item)
            HEADER.validate(header)
            found.append((header, payload))
    return found


def payload(sends: list[Send], key: Hashable, start: int = 0) -> bytes:
    """The bytes sent to key, checking that their offsets are contiguous from start."""
    out = b""
    position = start
    for header, data in frames(sends, key):
        assert header["offset"] == position
        out += data
        position += len(data)
    return out


def kinds(sends: list[Send], key: Hashable) -> list[str]:
    return [
        send.item["type"] if isinstance(send.item, dict) else "frame"  # type: ignore[misc]
        for send in sends
        if send.key == key
    ]


class Clock:
    def __init__(self) -> None:
        self.wall = 1_000
        self.mono = 0.0

    def wall_ms(self) -> int:
        return self.wall

    def monotonic(self) -> float:
        return self.mono


@dataclass
class FakeAccess:
    owners: dict[Hashable, dict[str, object]] = field(default_factory=dict)
    reasons: dict[Hashable, str | None] = field(default_factory=dict)

    def owner(self, key: Hashable) -> dict[str, object]:
        return self.owners.get(key, {"owner_gen": 1, "holder": "you"})

    def input_reason(self, key: Hashable) -> str | None:
        return self.reasons.get(key)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def access() -> FakeAccess:
    return FakeAccess()


def make(clock: Clock, access: FakeAccess, **kwargs: object) -> Session:
    return Session(
        INSTANCE,
        cols=80,
        rows=24,
        access=access,
        wall_ms=clock.wall_ms,
        monotonic=clock.monotonic,
        **kwargs,  # type: ignore[arg-type]
    )


def closed(reason: str) -> dict[str, object]:
    return {"open": False, "reason": reason}


# --- instance id ---------------------------------------------------------------


def identity(**changes: object) -> PaneIdentity:
    values: dict[str, object] = {
        "server_pid": 4242,
        "window_id": "@3",
        "pane_id": "%7",
        "pane_pid": 5150,
        "width": 80,
        "height": 24,
        "dead": False,
    }
    values.update(changes)
    return PaneIdentity(**values)  # type: ignore[arg-type]


def test_instance_id_names_the_server_window_pane_and_process() -> None:
    assert instance_id(identity()) == INSTANCE
    assert instance_id(identity(width=200, height=60, dead=True)) == INSTANCE
    assert instance_id(identity(pane_pid=5151)) == "i-4242-3-7-5151"
    assert instance_id(identity(window_id="@0", pane_id="%0")) == "i-4242-0-0-5150"


def test_instance_id_is_a_contract_id() -> None:
    HEADER.validate({"instance": instance_id(identity()), "out_gen": 1, "offset": 0})


# --- frames ----------------------------------------------------------------------


def test_encode_frame_puts_the_length_and_header_before_the_payload() -> None:
    frame = encode_frame("i-1-2-3-4", 5, 7, b"\x1b[0mhi")
    header = b'{"instance":"i-1-2-3-4","out_gen":5,"offset":7}'
    assert frame == len(header).to_bytes(4, "big") + header + b"\x1b[0mhi"
    assert parse(frame) == (
        {"instance": "i-1-2-3-4", "out_gen": 5, "offset": 7},
        b"\x1b[0mhi",
    )


def test_encode_frame_takes_the_largest_payload() -> None:
    data = b"x" * MAX_PAYLOAD
    assert parse(encode_frame(INSTANCE, 1, 0, data))[1] == data


@pytest.mark.parametrize(
    ("instance", "out_gen", "offset", "data"),
    [
        ("", 1, 0, b"x"),
        ("-x", 1, 0, b"x"),
        ("a b", 1, 0, b"x"),
        ("x" * 129, 1, 0, b"x"),
        (INSTANCE, 0, 0, b"x"),
        (INSTANCE, True, 0, b"x"),
        (INSTANCE, 1.0, 0, b"x"),
        (INSTANCE, 1, -1, b"x"),
        (INSTANCE, 1, True, b"x"),
        (INSTANCE, 1, 0, b""),
        (INSTANCE, 1, 0, b"x" * (MAX_PAYLOAD + 1)),
    ],
    ids=[
        "empty-id",
        "id-starts-with-dash",
        "id-with-space",
        "id-too-long",
        "gen-zero",
        "gen-bool",
        "gen-float",
        "offset-negative",
        "offset-bool",
        "empty-payload",
        "payload-too-large",
    ],
)
def test_encode_frame_refuses_what_the_contract_refuses(
    instance: str, out_gen: object, offset: object, data: bytes
) -> None:
    with pytest.raises(FrameError):
        encode_frame(instance, out_gen, offset, data)  # type: ignore[arg-type]
    assert issubclass(FrameError, ValueError)


def test_decode_frame_reverses_encode_frame() -> None:
    frame = encode_frame(INSTANCE, 9, 123, "한글\x1b[1m".encode())
    assert decode_frame(frame) == (
        {"instance": INSTANCE, "out_gen": 9, "offset": 123},
        "한글\x1b[1m".encode(),
    )


def raw(header: object, tail: bytes = b"x") -> bytes:
    text = json.dumps(header).encode() if not isinstance(header, bytes) else header
    return len(text).to_bytes(4, "big") + text + tail


def test_decode_frame_accepts_an_empty_payload() -> None:
    header = {"instance": INSTANCE, "out_gen": 1, "offset": 0}
    assert decode_frame(raw(header, b"")) == (header, b"")


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x00\x00\x00",
        b"\x00\x00\x00\x00{}",
        (4097).to_bytes(4, "big") + b"{" + b" " * 4095 + b"}",
        (100).to_bytes(4, "big") + b"{}",
        raw(b"not json"),
        raw(b"\xff\xfe"),
        raw([1, 2]),
        raw({"instance": INSTANCE, "out_gen": 1}),
        raw({"instance": INSTANCE, "out_gen": 1, "offset": 0, "extra": 1}),
        raw({"instance": INSTANCE, "out_gen": 0, "offset": 0}),
        raw({"instance": INSTANCE, "out_gen": True, "offset": 0}),
        raw({"instance": INSTANCE, "out_gen": 1, "offset": -1}),
        raw({"instance": "a b", "out_gen": 1, "offset": 0}),
    ],
    ids=[
        "empty",
        "short-length",
        "zero-length",
        "header-too-long",
        "length-past-the-end",
        "not-json",
        "not-utf8",
        "not-an-object",
        "missing-key",
        "extra-key",
        "gen-zero",
        "gen-bool",
        "offset-negative",
        "bad-instance",
    ],
)
def test_decode_frame_refuses_a_bad_frame(data: bytes) -> None:
    with pytest.raises(FrameError):
        decode_frame(data)


def test_decode_frame_turns_a_recursion_error_into_a_frame_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def deep(text: str) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(terminal.json, "loads", deep)
    with pytest.raises(FrameError) as caught:
        decode_frame(raw({"instance": INSTANCE, "out_gen": 1, "offset": 0}))
    assert isinstance(caught.value.__cause__, RecursionError)


# --- output log --------------------------------------------------------------------


def test_a_new_log_is_empty() -> None:
    log = OutputLog(16)
    assert (log.first, log.end) == (0, 0)
    assert log.read(0, 10) == b""


def test_the_log_keeps_the_last_retain_bytes() -> None:
    log = OutputLog(8)
    log.append(b"abcde")
    assert (log.first, log.end) == (0, 5)
    log.append(b"")
    assert (log.first, log.end) == (0, 5)
    log.append(b"fghij")
    assert (log.first, log.end) == (2, 10)
    assert log.read(2, 100) == b"cdefghij"
    assert log.read(4, 3) == b"efg"
    assert log.read(10, 5) == b""
    log.append(b"0123456789AB")
    assert (log.first, log.end) == (14, 22)
    assert log.read(14, 8) == b"456789AB"


def test_the_default_log_keeps_one_mebibyte() -> None:
    log = OutputLog()
    log.append(b"x" * (terminal.RETAIN + 5))
    assert (log.first, log.end) == (5, terminal.RETAIN + 5)


@pytest.mark.parametrize(("start", "limit"), [(1, 1), (11, 1), (5, -1)])
def test_the_log_refuses_a_read_outside_its_range(start: int, limit: int) -> None:
    log = OutputLog(8)
    log.append(b"0123456789")
    with pytest.raises(ValueError):
        log.read(start, limit)


# --- session: seeds, continuation, pumping -------------------------------------------


def test_the_first_generation_starts_from_the_wall_clock(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    assert session.out_gen == 1_000
    assert (session.instance, session.cols, session.rows) == (INSTANCE, 80, 24)
    assert (session.alive, session.ended_at, session.subscriber_count) == (
        True,
        None,
        0,
    )
    clock.wall = 0
    assert make(clock, access).out_gen == 1


def test_the_default_access_is_view_only(clock: Clock) -> None:
    session = Session(INSTANCE, cols=80, rows=24, wall_ms=clock.wall_ms)
    [opened] = messages(session.open("a", "p-1", None))
    assert opened["owner"] == {"owner_gen": 0, "holder": "none"}
    assert opened["input"] == closed("view_only")
    assert ViewOnly().input_reason("a") == "view_only"


def test_a_new_subscriber_gets_a_seed_of_the_whole_generation(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    assert session.feed(b"hello") == []
    sends = session.open("a", "p-1", None)
    assert kinds(sends, "a") == ["term_opened", "frame"]
    [opened] = messages(sends, "a")
    assert opened == {
        "type": "term_opened",
        "panel_id": "p-1",
        "instance": INSTANCE,
        "out_gen": 1_000,
        "mode": "seed",
        "start": 0,
        "missed_before": False,
        "cols": 80,
        "rows": 24,
        "alive": True,
        "owner": {"owner_gen": 1, "holder": "you"},
        "input": closed("resyncing"),
    }
    assert frames(sends, "a") == [
        ({"instance": INSTANCE, "out_gen": 1_000, "offset": 0}, b"hello")
    ]
    assert session.subscriber_count == 1


def test_a_seed_before_any_output_waits_for_the_first_byte(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    sends = session.open("a", "p-1", None)
    assert kinds(sends, "a") == ["term_opened"]
    assert session.input_state("a") == closed("resyncing")
    assert payload(session.feed(b"x"), "a") == b"x"
    [status] = messages(session.ack("a", 1_000, 1), "a")
    assert status["type"] == "term_status"
    assert status["input"] == closed("unsupported_terminal_state")


def test_the_resync_ends_when_the_seed_known_at_open_is_applied(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    session.feed(b"0123456789")
    session.open("a", "p-1", None)
    session.feed(b"more")
    assert messages(session.ack("a", 1_000, 9), "a") == []
    assert session.input_state("a") == closed("resyncing")
    [status] = messages(session.ack("a", 1_000, 10), "a")
    assert status == {
        "type": "term_status",
        "instance": INSTANCE,
        "alive": True,
        "cols": 80,
        "rows": 24,
        "owner": {"owner_gen": 1, "holder": "you"},
        "input": closed("unsupported_terminal_state"),
    }
    # Only once.
    assert messages(session.ack("a", 1_000, 14), "a") == []


def test_live_output_goes_to_every_subscriber_in_open_order(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    session.open("a", "p-1", None)
    session.open("b", "p-2", None)
    sends = session.feed(b"abc")
    assert [send.key for send in sends] == ["a", "b"]
    assert payload(sends, "a") == payload(sends, "b") == b"abc"


def test_a_resume_in_range_continues_from_the_cursor(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    session.feed(b"hello world")
    sends = session.open("b", "p-9", (1_000, 6))
    [opened] = messages(sends, "b")
    assert opened["mode"] == "continue"
    assert opened["start"] == 6
    assert "missed_before" not in opened
    assert opened["input"] == closed("unsupported_terminal_state")
    assert payload(sends, "b", 6) == b"world"


@pytest.mark.parametrize("cursor", [0, 11])
def test_a_resume_at_either_end_of_the_range_continues(
    clock: Clock, access: FakeAccess, cursor: int
) -> None:
    session = make(clock, access)
    session.feed(b"hello world")
    sends = session.open("b", "p-9", (1_000, cursor))
    assert messages(sends, "b")[0]["mode"] == "continue"
    assert payload(sends, "b", cursor) == b"hello world"[cursor:]


@pytest.mark.parametrize(
    "resume", [(999, 3), (1_001, 3), (1_000, 12)], ids=["old", "newer", "past-end"]
)
def test_a_resume_that_cannot_continue_gets_a_seed_and_a_missed_mark(
    clock: Clock, access: FakeAccess, resume: tuple[int, int]
) -> None:
    session = make(clock, access)
    session.feed(b"hello world")
    sends = session.open("b", "p-9", resume)
    [opened] = messages(sends, "b")
    assert (opened["mode"], opened["start"], opened["missed_before"]) == (
        "seed",
        0,
        True,
    )
    assert payload(sends, "b") == b"hello world"


def test_continuity_does_not_depend_on_where_the_stream_is_cut(
    clock: Clock, access: FakeAccess
) -> None:
    # A UTF-8 sequence, a CSI sequence and an OSC sequence, cut at every byte;
    # the frames are cut again by max_payload. The bytes must be identical.
    text = "가나\x1b[38;2;1;2;3m다\x1b]0;제목\x07라".encode()
    for cut in range(len(text) + 1):
        for size in (1, 3, 7):
            session = make(clock, access, max_payload=size)
            first = session.open("a", "p-1", None)
            first += session.feed(text[:cut])
            seen = payload(first, "a")
            session.close("a")
            later = session.open("a", "p-1", (1_000, len(seen)))
            later += session.feed(text[cut:])
            assert seen + payload(later, "a", len(seen)) == text, (cut, size)


def test_frames_are_cut_at_max_payload(clock: Clock, access: FakeAccess) -> None:
    session = make(clock, access, max_payload=4)
    session.open("a", "p-1", None)
    sends = session.feed(b"0123456789")
    assert [(h["offset"], d) for h, d in frames(sends, "a")] == [
        (0, b"0123"),
        (4, b"4567"),
        (8, b"89"),
    ]


# --- session: window and acks --------------------------------------------------------


def test_the_window_bounds_what_is_sent_before_an_ack(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access, window=10)
    session.open("a", "p-1", None)
    assert payload(session.feed(b"x" * 25), "a") == b"x" * 10
    assert payload(session.ack("a", 1_000, 4), "a", 10) == b"x" * 4
    assert payload(session.ack("a", 1_000, 14), "a", 14) == b"x" * 10
    assert payload(session.ack("a", 1_000, 24), "a", 24) == b"x"
    assert payload(session.feed(b"yz"), "a", 25) == b"yz"


@pytest.mark.parametrize(
    ("key", "out_gen", "applied"),
    [("a", 1_000, 11), ("a", 999, 5), ("zz", 1_000, 5)],
    ids=["past-what-was-sent", "other-generation", "unknown-key"],
)
def test_an_ack_that_cannot_be_true_is_ignored(
    clock: Clock, access: FakeAccess, key: str, out_gen: int, applied: int
) -> None:
    session = make(clock, access, window=10)
    session.open("a", "p-1", None)
    session.feed(b"x" * 25)
    assert session.ack(key, out_gen, applied) == []
    # The window is still full: nothing more goes out.
    assert session.feed(b"y") == []
    assert payload(session.ack("a", 1_000, 10), "a", 10) == b"x" * 10


def test_an_ack_that_goes_back_is_ignored(clock: Clock, access: FakeAccess) -> None:
    session = make(clock, access, window=10)
    session.open("a", "p-1", None)
    session.feed(b"x" * 25)
    session.ack("a", 1_000, 8)
    assert session.ack("a", 1_000, 3) == []
    assert payload(session.ack("a", 1_000, 9), "a", 18) == b"x"


def test_a_slow_subscriber_does_not_hold_back_another(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access, window=4)
    session.open("slow", "p-1", None)
    session.open("fast", "p-2", None)
    got = b""
    for chunk in (b"abcd", b"efgh", b"ijkl"):
        sends = session.feed(chunk)
        got += payload(sends, "fast", len(got))
        sends = session.ack("fast", 1_000, len(got))
        got += payload(sends, "fast", len(got))
    assert got == b"abcdefghijkl"


# --- session: expiry and new generations --------------------------------------------


def test_a_subscriber_whose_next_byte_left_the_log_expires(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access, retain=8, window=4)
    session.open("slow", "p-1", None)
    session.open("fast", "p-2", None)
    session.feed(b"0123")
    session.ack("fast", 1_000, 4)
    session.feed(b"45678901")  # end 12, first 4: slow's next (4) is still kept
    assert session.wants_generation() is False
    assert session.input_state("slow") == closed("resyncing")
    session.ack("fast", 1_000, 8)
    session.feed(b"2345")  # end 16, first 8: slow's next (4) is gone
    assert session.input_state("slow") == closed("resyncing")
    assert session.wants_generation() is False  # less than REGEN_INTERVAL
    clock.mono = 1.0
    assert session.wants_generation() is True
    clock.wall = 5_000
    sends = session.start_generation()
    assert session.out_gen == 5_000
    assert messages(sends, "slow") == [
        {
            "type": "term_reset",
            "instance": INSTANCE,
            "out_gen": 5_000,
            "reason": "cursor_expired",
        }
    ]
    assert messages(sends, "fast") == [
        {
            "type": "term_reset",
            "instance": INSTANCE,
            "out_gen": 5_000,
            "reason": "new_generation",
        }
    ]
    assert [send.key for send in sends] == ["slow", "fast"]
    assert session.wants_generation() is False
    # Both start the new generation from 0.
    sends = session.feed(b"new")
    assert payload(sends, "slow") == payload(sends, "fast") == b"new"
    assert frames(sends, "slow")[0][0]["out_gen"] == 5_000


def test_no_new_generation_is_wanted_without_a_waiting_subscriber(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    session.open("a", "p-1", None)
    clock.mono = 100.0
    assert session.wants_generation() is False


def test_a_new_subscriber_waits_when_the_generation_start_is_gone(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access, retain=4)
    session.feed(b"012345")
    assert session.open("late", "p-3", None) == []
    assert session.open("back", "p-4", (1_000, 1)) == []
    assert session.subscriber_count == 2
    assert session.input_state("late") == closed("resyncing")
    assert session.feed(b"6") == []
    assert session.resize(100, 30) == []  # nothing opened yet
    clock.mono = 2.0
    clock.wall = 500  # behind: the generation still grows by one
    sends = session.start_generation()
    assert session.out_gen == 1_001
    [late] = messages(sends, "late")
    [back] = messages(sends, "back")
    assert (late["type"], late["mode"], late["start"], late["out_gen"]) == (
        "term_opened",
        "seed",
        0,
        1_001,
    )
    assert (late["panel_id"], back["panel_id"]) == ("p-3", "p-4")
    assert (late["missed_before"], back["missed_before"]) == (False, True)
    assert (late["cols"], late["rows"]) == (100, 30)
    assert late["input"] == closed("resyncing")
    assert frames(sends, "late") == []


def test_a_resume_from_an_old_generation_gets_a_seed(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    session.open("a", "p-1", None)
    session.feed(b"old")
    clock.mono = 1.0
    session.start_generation()
    session.feed(b"new")
    session.close("a")
    sends = session.open("a", "p-1", (1_000, 3))
    [opened] = messages(sends, "a")
    assert (opened["mode"], opened["out_gen"], opened["missed_before"]) == (
        "seed",
        1_001,
        True,
    )
    assert payload(sends, "a") == b"new"


def test_a_seed_at_a_generation_start_resyncs_after_its_first_byte(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    session.open("a", "p-1", None)
    clock.mono = 1.0
    session.start_generation()
    assert session.input_state("a") == closed("resyncing")
    session.feed(b"xy")
    [status] = messages(session.ack("a", 1_001, 1), "a")
    assert status["input"] == closed("unsupported_terminal_state")


# --- session: subscribers ------------------------------------------------------------


def test_the_subscriber_limit_refuses_one_more(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access, max_subscribers=2)
    session.open("a", "p-1", None)
    session.open("b", "p-2", None)
    with pytest.raises(SessionFull):
        session.open("c", "p-3", None)
    assert session.subscriber_count == 2
    sends = session.feed(b"x")
    assert [send.key for send in sends] == ["a", "b"]
    # Opening a key that is already subscribed replaces it, even when full.
    assert messages(session.open("a", "p-9", (1_000, 1)), "a")[0]["mode"] == "continue"
    assert session.subscriber_count == 2


def test_the_default_subscriber_limit_is_sixteen(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    for number in range(16):
        session.open(number, "p-1", None)
    with pytest.raises(SessionFull):
        session.open(16, "p-1", None)


def test_opening_again_moves_the_key_to_the_back(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    session.open("a", "p-1", None)
    session.open("b", "p-2", None)
    session.open("a", "p-1", None)
    assert [send.key for send in session.feed(b"x")] == ["b", "a"]


def test_close_stops_the_output(clock: Clock, access: FakeAccess) -> None:
    session = make(clock, access)
    session.open("a", "p-1", None)
    assert session.close("a") is None
    assert session.close("nobody") is None
    assert session.feed(b"x") == []
    assert session.ack("a", 1_000, 1) == []
    assert session.subscriber_count == 0


# --- session: input state, resize, end, status --------------------------------------


def test_the_input_reasons_come_in_order(
    clock: Clock, access: FakeAccess, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = make(clock, access)
    session.feed(b"abc")
    session.open("a", "p-1", None)
    access.reasons["a"] = "not_owner"
    assert session.input_state("a") == closed("not_owner")
    access.reasons["a"] = None
    assert session.input_state("a") == closed("resyncing")
    session.ack("a", 1_000, 3)
    assert session.input_state("a") == closed("unsupported_terminal_state")
    monkeypatch.setattr(terminal, "SEED_INPUT_ACCEPTED", True)
    assert session.input_state("a") == {"open": True}
    access.reasons["a"] = "input_locked"
    session.end("2026-12-10T06:00:00Z")
    assert session.input_state("a") == closed("instance_ended")


def test_a_resync_still_closes_input_when_seeds_are_accepted(
    clock: Clock, access: FakeAccess, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(terminal, "SEED_INPUT_ACCEPTED", True)
    session = make(clock, access)
    session.feed(b"abc")
    [opened] = messages(session.open("a", "p-1", None), "a")
    assert opened["input"] == closed("resyncing")
    [status] = messages(session.ack("a", 1_000, 3), "a")
    assert status["input"] == {"open": True}


def test_resize_tells_every_opened_subscriber(clock: Clock, access: FakeAccess) -> None:
    session = make(clock, access)
    session.open("a", "p-1", None)
    session.open("b", "p-2", None)
    access.owners["b"] = {"owner_gen": 1, "holder": "other", "device": "ipad"}
    sends = session.resize(100, 30)
    assert (session.cols, session.rows) == (100, 30)
    assert [send.key for send in sends] == ["a", "b"]
    [b] = messages(sends, "b")
    assert (b["type"], b["cols"], b["rows"], b["owner"]) == (
        "term_status",
        100,
        30,
        {"owner_gen": 1, "holder": "other", "device": "ipad"},
    )
    [opened] = messages(session.open("c", "p-3", None), "c")
    assert (opened["cols"], opened["rows"]) == (100, 30)


@pytest.mark.parametrize(
    ("cols", "rows"), [(0, 24), (80, 0), (1001, 24), (80, 1001), (True, 24), (80.0, 24)]
)
def test_resize_refuses_a_size_out_of_range(
    clock: Clock, access: FakeAccess, cols: object, rows: object
) -> None:
    session = make(clock, access)
    session.open("a", "p-1", None)
    with pytest.raises(ValueError):
        session.resize(cols, rows)  # type: ignore[arg-type]
    assert (session.cols, session.rows) == (80, 24)


def test_resize_takes_both_ends_of_the_range(clock: Clock, access: FakeAccess) -> None:
    session = make(clock, access)
    session.resize(1, 1000)
    assert (session.cols, session.rows) == (1, 1000)


def test_an_ended_instance_stays_readable(clock: Clock, access: FakeAccess) -> None:
    session = make(clock, access)
    session.open("a", "p-1", None)
    sends = session.end("2026-12-10T06:00:00Z")
    assert messages(sends, "a") == [
        {
            "type": "term_status",
            "instance": INSTANCE,
            "alive": False,
            "ended_at": "2026-12-10T06:00:00Z",
            "cols": 80,
            "rows": 24,
            "owner": {"owner_gen": 1, "holder": "you"},
            "input": closed("instance_ended"),
        }
    ]
    assert (session.alive, session.ended_at) == (False, "2026-12-10T06:00:00Z")
    assert session.end("2026-12-10T07:00:00Z") == []
    assert session.ended_at == "2026-12-10T06:00:00Z"
    assert payload(session.feed(b"last words"), "a") == b"last words"
    [opened] = messages(session.open("b", "p-2", None), "b")
    assert (opened["alive"], opened["ended_at"]) == (False, "2026-12-10T06:00:00Z")
    assert opened["input"] == closed("instance_ended")


def test_an_ended_instance_answers_a_subscriber_it_cannot_seed(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access, retain=4)
    session.open("a", "p-1", None)
    session.feed(b"012345")  # the generation start is gone
    session.end("2026-12-10T06:00:00Z")
    clock.mono = 10.0
    sends = session.open("late", "p-2", None)
    assert messages(sends, "late") == [
        {
            "type": "term_opened",
            "panel_id": "p-2",
            "instance": INSTANCE,
            "out_gen": 1_000,
            "mode": "seed",
            "start": 6,
            "missed_before": True,
            "cols": 80,
            "rows": 24,
            "alive": False,
            "ended_at": "2026-12-10T06:00:00Z",
            "owner": {"owner_gen": 1, "holder": "you"},
            "input": closed("instance_ended"),
        }
    ]
    assert frames(sends, "late") == []
    assert session.wants_generation() is False
    # No middle bytes go into its empty parser, now or later.
    assert frames(session.feed(b"6"), "late") == []
    assert session.ack("late", 1_000, 6) == []
    assert session.subscriber_count == 2
    [status] = messages(session.status(), "late")
    assert status["alive"] is False


def test_ending_answers_subscribers_that_waited_for_a_generation(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access, retain=4)
    session.open("a", "p-1", None)
    session.feed(b"012345")
    session.open("late", "p-2", None)
    session.open("back", "p-3", (999, 2))
    assert session.wants_generation() is False  # within REGEN_INTERVAL
    sends = session.end("2026-12-10T06:00:00Z")
    assert [send.key for send in sends] == ["a", "late", "back"]
    [a] = messages(sends, "a")
    [late] = messages(sends, "late")
    [back] = messages(sends, "back")
    assert (a["type"], a["alive"]) == ("term_status", False)
    for opened, panel in ((late, "p-2"), (back, "p-3")):
        assert (opened["type"], opened["panel_id"], opened["mode"]) == (
            "term_opened",
            panel,
            "seed",
        )
        assert (opened["start"], opened["missed_before"], opened["alive"]) == (
            6,
            True,
            False,
        )
    clock.mono = 10.0
    assert session.wants_generation() is False
    assert session.end("2026-12-10T07:00:00Z") == []


def test_an_expired_subscriber_of_an_ended_instance_wants_no_generation(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access, retain=4, window=2)
    session.open("a", "p-1", None)
    session.feed(b"0123456789")  # a's next byte (2) is gone
    session.end("2026-12-10T06:00:00Z")
    clock.mono = 10.0
    assert session.wants_generation() is False


def test_an_ended_instance_still_seeds_while_its_start_is_kept(
    clock: Clock, access: FakeAccess
) -> None:
    session = make(clock, access)
    session.feed(b"bye")
    session.end("2026-12-10T06:00:00Z")
    sends = session.open("b", "p-2", None)
    [opened] = messages(sends, "b")
    assert (opened["mode"], opened["start"], opened["missed_before"]) == (
        "seed",
        0,
        False,
    )
    assert payload(sends, "b") == b"bye"


def test_status_tells_every_opened_subscriber(clock: Clock, access: FakeAccess) -> None:
    session = make(clock, access, retain=2)
    session.open("a", "p-1", None)
    session.feed(b"xyz")
    session.open("late", "p-2", None)  # waits for a new generation
    access.owners["a"] = {"owner_gen": 2, "holder": "you"}
    sends = session.status()
    assert [send.key for send in sends] == ["a"]
    assert messages(sends, "a")[0]["owner"] == {"owner_gen": 2, "holder": "you"}


# --- pty source ----------------------------------------------------------------


@pytest.fixture
def loop() -> Iterator[asyncio.AbstractEventLoop]:
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


def spin(loop: asyncio.AbstractEventLoop, seconds: float = 0.05) -> None:
    loop.run_until_complete(asyncio.sleep(seconds))


def fd_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


class FakeProc:
    """A Popen stand-in: keeps a copy of the slave end so a test can write output."""

    def __init__(self, world: Pty, argv: list[str], **kwargs: object) -> None:
        self.world = world
        self.argv = argv
        self.kwargs = kwargs
        self.pid = 4321
        self.returncode: int | None = world.exit_code
        self.waits: list[float | None] = []
        out = kwargs["stdout"]
        assert isinstance(out, int)
        self.writer = os.dup(out)

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.world.hang and timeout is not None:
            raise subprocess.TimeoutExpired(self.argv, timeout)
        self.returncode = -15
        return self.returncode


@dataclass
class Pty:
    """The fake pty world: a pipe for the pty, a fake process, recorded calls."""

    master: int = -1
    slave: int = -1
    procs: list[FakeProc] = field(default_factory=list)
    winsizes: list[tuple[int, int, int]] = field(default_factory=list)
    kills: list[tuple[int, int]] = field(default_factory=list)
    events: list[object] = field(default_factory=list)
    reads: list[bytes | Exception] | None = None
    read_calls: list[tuple[int, int]] = field(default_factory=list)
    popen_error: Exception | None = None
    winsize_error: Exception | None = None
    kill_error: OSError | None = None
    exit_code: int | None = None
    hang: bool = False

    def openpty(self) -> tuple[int, int]:
        self.master, self.slave = os.pipe()
        return self.master, self.slave

    def set_winsize(self, fd: int, cols: int, rows: int) -> None:
        self.winsizes.append((fd, cols, rows))
        if self.winsize_error is not None:
            raise self.winsize_error

    def popen(self, argv: list[str], **kwargs: object) -> FakeProc:
        if self.popen_error is not None:
            raise self.popen_error
        proc = FakeProc(self, list(argv), **kwargs)
        self.procs.append(proc)
        return proc

    def killpg(self, pid: int, number: int) -> None:
        self.kills.append((pid, number))
        if self.kill_error is not None:
            raise self.kill_error

    def read(self, fd: int, size: int) -> bytes:
        self.read_calls.append((fd, size))
        if self.reads is None:
            return os.read(fd, size)
        if not self.reads:
            raise BlockingIOError
        item = self.reads.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def source(self, loop: asyncio.AbstractEventLoop, **kwargs: object) -> PtySource:
        return PtySource(
            ["/opt/local/bin/tmux", "attach"],
            cols=80,
            rows=24,
            on_data=lambda data: self.events.append(data),
            on_exit=lambda: self.events.append("exit"),
            loop=loop,
            openpty=self.openpty,
            set_winsize=self.set_winsize,
            popen=self.popen,
            killpg=self.killpg,
            read=self.read,
            **kwargs,  # type: ignore[arg-type]
        )

    def cleanup(self) -> None:
        for fd in (self.master, self.slave, *(p.writer for p in self.procs)):
            if fd >= 0 and fd_open(fd):
                os.close(fd)


@pytest.fixture
def pty() -> Iterator[Pty]:
    world = Pty()
    yield world
    world.cleanup()


def test_start_runs_the_client_on_the_pty_in_a_new_session(
    pty: Pty, loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMUX", "/tmp/tmux-501/default,1,0")
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setenv("ROTA_TEST_KEEP", "1")
    source = pty.source(loop)
    source.start()
    [proc] = pty.procs
    assert proc.argv == ["/opt/local/bin/tmux", "attach"]
    kwargs = dict(proc.kwargs)
    env = kwargs.pop("env")
    preexec = kwargs.pop("preexec_fn")
    assert kwargs == {
        "stdin": pty.slave,
        "stdout": pty.slave,
        "stderr": pty.slave,
        "start_new_session": True,
        "close_fds": True,
    }
    assert callable(preexec)
    assert isinstance(env, dict)
    assert env["TERM"] == TERM == "xterm-256color"
    assert env["ROTA_TEST_KEEP"] == "1"
    assert "TMUX" not in env and "TMUX_PANE" not in env
    assert pty.winsizes == [(pty.slave, 80, 24)]
    assert not fd_open(pty.slave)
    assert os.get_blocking(pty.master) is False
    source.close()


def test_the_child_takes_the_pty_as_its_controlling_terminal(
    pty: Pty, loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(terminal.fcntl, "ioctl", lambda *args: calls.append(args))
    source = pty.source(loop)
    source.start()
    pty.procs[0].kwargs["preexec_fn"]()  # type: ignore[operator]
    assert calls == [(0, termios.TIOCSCTTY, 0)]
    source.close()


def test_a_given_environment_is_used_as_it_is(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    source = pty.source(loop, env={"PATH": "/usr/bin"})
    source.start()
    assert pty.procs[0].kwargs["env"] == {"PATH": "/usr/bin"}
    source.close()


def test_output_waiting_together_arrives_in_one_batch(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    source = pty.source(loop)
    source.start()
    writer = pty.procs[0].writer
    os.write(writer, b"abc")
    os.write(writer, "한".encode())
    spin(loop)
    assert pty.events == [b"abc" + "한".encode()]
    os.write(writer, b"\x1b[0m")
    spin(loop)
    assert pty.events == [b"abc" + "한".encode(), b"\x1b[0m"]
    assert all(call == (pty.master, READ_CHUNK) for call in pty.read_calls)
    source.close()


def test_a_batch_stops_at_batch_max(pty: Pty, loop: asyncio.AbstractEventLoop) -> None:
    chunk = b"x" * READ_CHUNK
    pty.reads = [chunk] * 5
    source = pty.source(loop)
    source.start()
    os.write(pty.procs[0].writer, b"!")  # makes the fd readable; never read
    spin(loop)
    assert [len(item) for item in pty.events if isinstance(item, bytes)] == [
        BATCH_MAX,
        READ_CHUNK,
    ]
    assert BATCH_MAX == 4 * READ_CHUNK
    source.close()


def test_the_end_of_output_delivers_the_rest_then_exits_once(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    source = pty.source(loop)
    source.start()
    proc = pty.procs[0]
    os.write(proc.writer, b"bye")
    os.close(proc.writer)
    spin(loop)
    assert pty.events == [b"bye", "exit"]
    assert not fd_open(pty.master)
    spin(loop)
    assert pty.events == [b"bye", "exit"]
    source.resize(100, 30)  # closed: nothing happens
    assert pty.winsizes == [(pty.slave, 80, 24)]


def test_an_io_error_is_the_end_of_output_too(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    pty.reads = [b"last", OSError(errno.EIO, "Input/output error")]
    source = pty.source(loop)
    source.start()
    os.write(pty.procs[0].writer, b"!")
    spin(loop)
    assert pty.events == [b"last", "exit"]
    assert not fd_open(pty.master)


def test_a_client_that_cannot_start_leaves_no_descriptor(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    pty.popen_error = FileNotFoundError(2, "No such file or directory")
    source = pty.source(loop)
    with pytest.raises(FileNotFoundError):
        source.start()
    assert not fd_open(pty.master)
    assert not fd_open(pty.slave)


@pytest.mark.parametrize(
    "where, error",
    [
        ("popen", ValueError("bad argument")),
        ("popen", subprocess.SubprocessError("Exception occurred in preexec_fn.")),
        ("popen", PermissionError(1, "Operation not permitted")),
        ("winsize", ValueError("bad size")),
        ("winsize", OSError(25, "Inappropriate ioctl for device")),
    ],
    ids=[
        "popen-value",
        "popen-subprocess",
        "popen-os",
        "winsize-value",
        "winsize-os",
    ],
)
def test_any_failure_before_the_client_runs_leaves_no_descriptor(
    pty: Pty, loop: asyncio.AbstractEventLoop, where: str, error: Exception
) -> None:
    if where == "popen":
        pty.popen_error = error
    else:
        pty.winsize_error = error
    source = pty.source(loop)
    with pytest.raises(type(error)) as caught:
        source.start()
    assert caught.value is error
    assert not fd_open(pty.master)
    assert not fd_open(pty.slave)
    assert pty.procs == []
    assert pty.kills == []


def fail_add_reader(
    loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch
) -> RuntimeError:
    error = RuntimeError("add_reader failed")

    def add_reader(fd: int, callback: object, *args: object) -> None:
        raise error

    monkeypatch.setattr(loop, "add_reader", add_reader)
    return error


def fail_set_blocking(
    loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch
) -> OSError:
    error = OSError(errno.EBADF, "Bad file descriptor")

    def set_blocking(fd: int, blocking: bool) -> None:
        raise error

    monkeypatch.setattr(terminal.os, "set_blocking", set_blocking)
    return error


@pytest.mark.parametrize("fail", [fail_add_reader, fail_set_blocking])
def test_a_failure_after_the_client_runs_stops_and_reaps_it(
    pty: Pty,
    loop: asyncio.AbstractEventLoop,
    monkeypatch: pytest.MonkeyPatch,
    fail: object,
) -> None:
    error = fail(loop, monkeypatch)  # type: ignore[operator]
    source = pty.source(loop)
    with pytest.raises(type(error)) as caught:
        source.start()
    assert caught.value is error
    monkeypatch.undo()
    [proc] = pty.procs
    assert not fd_open(pty.master)
    assert not fd_open(pty.slave)
    assert pty.kills == [(4321, signal.SIGTERM)]
    assert proc.waits == [CLOSE_WAIT]
    source.close()  # already closed: nothing more
    assert pty.kills == [(4321, signal.SIGTERM)]
    assert proc.waits == [CLOSE_WAIT]
    os.close(proc.writer)
    spin(loop)
    assert pty.events == []


def test_a_failure_after_the_client_runs_kills_one_that_does_not_stop(
    pty: Pty, loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch
) -> None:
    pty.hang = True
    fail_add_reader(loop, monkeypatch)
    source = pty.source(loop)
    with pytest.raises(RuntimeError):
        source.start()
    assert pty.kills == [(4321, signal.SIGTERM), (4321, signal.SIGKILL)]
    assert pty.procs[0].waits == [CLOSE_WAIT, None]
    assert not fd_open(pty.master)


def test_a_failure_after_the_client_finished_sends_no_signal(
    pty: Pty, loop: asyncio.AbstractEventLoop, monkeypatch: pytest.MonkeyPatch
) -> None:
    pty.exit_code = 1
    fail_add_reader(loop, monkeypatch)
    source = pty.source(loop)
    with pytest.raises(RuntimeError):
        source.start()
    assert pty.kills == []
    assert not fd_open(pty.master)
    assert not fd_open(pty.slave)


def test_the_end_of_output_stops_a_client_that_still_runs_without_waiting(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    source = pty.source(loop)
    source.start()
    proc = pty.procs[0]
    os.close(proc.writer)
    spin(loop)
    assert pty.events == ["exit"]
    assert pty.kills == [(4321, signal.SIGTERM)]
    assert proc.waits == []
    assert source.reap() is False
    assert pty.kills == [(4321, signal.SIGTERM)]
    proc.returncode = -15
    assert source.reap() is True
    assert proc.waits == []


def test_the_end_of_output_of_a_finished_client_sends_no_signal(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    pty.exit_code = 0
    source = pty.source(loop)
    source.start()
    os.close(pty.procs[0].writer)
    spin(loop)
    assert pty.events == ["exit"]
    assert pty.kills == []
    assert source.reap() is True


@pytest.mark.parametrize(
    "error",
    [ProcessLookupError(), PermissionError(1, "Operation not permitted")],
    ids=["gone", "not-permitted"],
)
def test_a_failed_signal_at_the_end_of_output_still_exits_once(
    pty: Pty, loop: asyncio.AbstractEventLoop, error: OSError
) -> None:
    pty.kill_error = error
    source = pty.source(loop)
    source.start()
    os.close(pty.procs[0].writer)
    spin(loop)
    assert pty.events == ["exit"]
    assert pty.kills == [(4321, signal.SIGTERM)]
    spin(loop)
    assert pty.events == ["exit"]


def test_close_after_the_end_of_output_waits_for_the_client(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    source = pty.source(loop)
    source.start()
    proc = pty.procs[0]
    os.close(proc.writer)
    spin(loop)
    source.close()
    assert proc.waits == [CLOSE_WAIT]
    assert source.reap() is True


def test_reap_of_a_source_that_never_started_is_done(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    source = pty.source(loop)
    assert source.reap() is True
    assert pty.kills == []


def test_reap_never_signals_or_waits(pty: Pty, loop: asyncio.AbstractEventLoop) -> None:
    source = pty.source(loop)
    source.start()
    proc = pty.procs[0]
    assert source.reap() is False
    assert source.reap() is False
    assert pty.kills == []
    assert proc.waits == []
    assert fd_open(pty.master)
    source.close()


def test_resize_sets_the_size_of_the_pty(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    source = pty.source(loop)
    source.start()
    source.resize(100, 30)
    assert pty.winsizes == [(pty.slave, 80, 24), (pty.master, 100, 30)]
    source.close()
    source.resize(120, 40)
    assert len(pty.winsizes) == 2


def test_write_goes_to_the_pty_master(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    written: list[tuple[int, bytes]] = []

    def write(fd: int, data: bytes) -> int:
        written.append((fd, data))
        return 3

    source = pty.source(loop, write=write)
    source.start()
    assert source.write(b"hello") == 3
    assert written == [(pty.master, b"hello")]
    source.close()


def test_write_passes_on_a_blocked_pty(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    def write(fd: int, data: bytes) -> int:
        raise BlockingIOError

    source = pty.source(loop, write=write)
    source.start()
    with pytest.raises(BlockingIOError):
        source.write(b"x")
    source.close()


def test_write_without_a_pty_is_an_os_error(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    written: list[bytes] = []
    source = pty.source(loop, write=lambda fd, data: written.append(data) or 1)
    with pytest.raises(OSError):
        source.write(b"x")  # never started
    source.start()
    source.close()
    with pytest.raises(OSError):
        source.write(b"x")  # closed
    assert written == []


def test_close_stops_the_client_and_never_reports_an_exit(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    source = pty.source(loop)
    source.start()
    source.close()
    proc = pty.procs[0]
    assert pty.kills == [(4321, signal.SIGTERM)]
    assert proc.waits == [CLOSE_WAIT]
    assert not fd_open(pty.master)
    source.close()
    assert pty.kills == [(4321, signal.SIGTERM)]
    os.close(proc.writer)
    spin(loop)
    assert pty.events == []


def test_close_kills_a_client_that_does_not_stop(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    pty.hang = True
    source = pty.source(loop)
    source.start()
    source.close()
    assert pty.kills == [(4321, signal.SIGTERM), (4321, signal.SIGKILL)]
    assert pty.procs[0].waits == [CLOSE_WAIT, None]


def test_close_leaves_a_finished_client_alone(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    pty.exit_code = 0
    source = pty.source(loop)
    source.start()
    source.close()
    assert pty.kills == []


def test_close_ignores_a_client_that_is_already_gone(
    pty: Pty, loop: asyncio.AbstractEventLoop
) -> None:
    pty.kill_error = ProcessLookupError()
    source = pty.source(loop)
    source.start()
    source.close()
    assert pty.kills == [(4321, signal.SIGTERM)]


# --- pane terminal -------------------------------------------------------------------


@dataclass
class FakeTmux:
    current: PaneIdentity | Exception = field(default_factory=identity)
    calls: list[tuple[object, ...]] = field(default_factory=list)
    resize_error: Exception | None = None
    group_error: Exception | None = None
    select_error: Exception | None = None
    log: list[tuple[str, int]] | None = None

    def identify(self, pane_id: str) -> PaneIdentity:
        self.calls.append(("identify", pane_id))
        if isinstance(self.current, Exception):
            raise self.current
        return self.current

    def set_window_manual(self, window_id: str) -> None:
        self.calls.append(("manual", window_id))

    def resize_window(self, window_id: str, cols: int, rows: int) -> None:
        self.calls.append(("resize", window_id, cols, rows))
        if self.resize_error is not None:
            raise self.resize_error

    def open_group(self, pane_id: str, window_id: str) -> str:
        self.calls.append(("open_group", pane_id, window_id))
        if self.group_error is not None:
            raise self.group_error
        return "ws-p" + pane_id[1:]

    def select_group_window(self, name: str, window_id: str) -> None:
        self.calls.append(("select", name, window_id))
        if self.log is not None:
            self.log.append(("select", 0))
        if self.select_error is not None:
            raise self.select_error

    def kill_group(self, name: str) -> bool:
        self.calls.append(("kill_group", name))
        return True

    def attach_argv(self, name: str) -> list[str]:
        return ["/opt/local/bin/tmux", "attach", name]


class FakeSource:
    def __init__(self, world: Panes, argv: list[str], **kwargs: object) -> None:
        self.world = world
        self.argv = argv
        self.kwargs = kwargs
        self.started = False
        self.closed = False
        self.done = False
        self.reaps = 0
        self.sizes: list[tuple[int, int]] = []
        world.sources.append(self)

    def start(self) -> None:
        self.world.log.append(("start", len(self.world.sources)))
        if self.world.start_error is not None:
            raise self.world.start_error
        self.started = True

    def resize(self, cols: int, rows: int) -> None:
        self.sizes.append((cols, rows))

    def write(self, data: bytes) -> int:
        self.world.writes.append(data)
        return len(data) if self.world.write_size is None else self.world.write_size

    def reap(self) -> bool:
        self.reaps += 1
        return self.done

    def close(self) -> None:
        self.world.log.append(("close", self.world.sources.index(self) + 1))
        self.closed = True

    def data(self, data: bytes) -> None:
        self.kwargs["on_data"](data)  # type: ignore[operator]

    def exit(self) -> None:
        self.kwargs["on_exit"]()  # type: ignore[operator]


@dataclass
class Panes:
    clock: Clock
    access: FakeAccess
    tmux: FakeTmux = field(default_factory=FakeTmux)
    sources: list[FakeSource] = field(default_factory=list)
    sent: list[list[Send]] = field(default_factory=list)
    log: list[tuple[str, int]] = field(default_factory=list)
    start_error: Exception | None = None
    writes: list[bytes] = field(default_factory=list)
    write_size: int | None = None

    def source(self, argv: list[str], **kwargs: object) -> FakeSource:
        return FakeSource(self, argv, **kwargs)

    def send(self, sends: list[Send]) -> None:
        self.log.append(("send", len(sends)))
        self.sent.append(sends)

    def all_sent(self) -> list[Send]:
        return [send for batch in self.sent for send in batch]

    def make(self, loop: asyncio.AbstractEventLoop) -> PaneTerminal:
        return PaneTerminal(
            self.tmux,  # type: ignore[arg-type]
            "%7",
            send=self.send,
            loop=loop,
            access=self.access,
            source=self.source,  # type: ignore[arg-type]
            wall_ms=self.clock.wall_ms,
            monotonic=self.clock.monotonic,
            now_iso=lambda: "2026-12-10T06:30:00Z",
        )


@pytest.fixture
def panes(clock: Clock, access: FakeAccess) -> Panes:
    return Panes(clock, access)


def test_start_identifies_the_pane_and_attaches_one_client(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    panes.tmux.current = identity(width=120, height=40)
    pane = panes.make(loop)
    session = pane.start()
    assert pane.session is session
    assert (session.instance, session.cols, session.rows, session.alive) == (
        INSTANCE,
        120,
        40,
        True,
    )
    # m-ws-group: the client attaches to the instance's grouped session.
    assert panes.tmux.calls == [
        ("identify", "%7"),
        ("manual", "@3"),
        ("open_group", "%7", "@3"),
    ]
    assert pane.group == "ws-p7"
    [source] = panes.sources
    assert source.argv == ["/opt/local/bin/tmux", "attach", "ws-p7"]
    assert (source.kwargs["cols"], source.kwargs["rows"]) == (120, 40)
    assert source.kwargs["loop"] is loop
    assert source.started
    assert panes.sent == []


def test_start_of_a_dead_pane_ends_the_session_at_once(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    panes.tmux.current = identity(dead=True)
    session = panes.make(loop).start()
    assert (session.alive, session.ended_at) == (False, "2026-12-10T06:30:00Z")
    assert panes.sources[0].started


def test_start_passes_on_a_tmux_failure(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    panes.tmux.current = TmuxError("tmux display-message exited 1")
    with pytest.raises(TmuxError):
        panes.make(loop).start()
    assert panes.sources == []


def test_start_passes_on_a_failed_group_and_attaches_nothing(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    panes.tmux.group_error = TmuxError("tmux new-session exited 1")
    pane = panes.make(loop)
    with pytest.raises(TmuxError):
        pane.start()
    assert panes.sources == []
    assert pane.group is None
    pane.stop()
    assert ("kill_group", "ws-p7") not in panes.tmux.calls


def test_a_new_pane_terminal_has_no_group(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    assert panes.make(loop).group is None


def test_stop_kills_the_group_once(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.stop()
    assert panes.sources[0].closed
    assert panes.tmux.calls.count(("kill_group", "ws-p7")) == 1
    pane.stop()
    assert panes.tmux.calls.count(("kill_group", "ws-p7")) == 1


def test_a_new_client_selects_the_window_in_the_group_first(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    panes.sources[0].data(b"x" * (terminal.RETAIN + 1))
    pane.open("late", "p-2", None)
    panes.tmux.log = panes.log
    panes.clock.mono = 1.0
    panes.log.clear()
    pane.tick()
    assert panes.log == [("select", 0), ("close", 1), ("send", 2), ("start", 2)]
    assert panes.tmux.calls[-1] == ("select", "ws-p7", "@3")
    assert panes.sources[1].argv == ["/opt/local/bin/tmux", "attach", "ws-p7"]


def test_a_failed_window_select_keeps_the_old_client_and_tries_later(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    panes.sources[0].data(b"x" * (terminal.RETAIN + 1))
    pane.open("late", "p-2", None)
    panes.tmux.select_error = TmuxError("tmux select-window exited 1")
    panes.clock.mono = 1.0
    sent_before = len(panes.sent)
    pane.tick()
    assert len(panes.sources) == 1
    assert not panes.sources[0].closed
    assert len(panes.sent) == sent_before
    selects = [c for c in panes.tmux.calls if c[0] == "select"]
    assert len(selects) == 1
    panes.tmux.select_error = None
    panes.clock.mono = 2.0
    pane.tick()
    assert len(panes.sources) == 2 and panes.sources[1].started
    assert panes.sources[0].closed


def test_output_reaches_the_subscribers(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    panes.sources[0].data(b"hello")
    sends = panes.all_sent()
    assert kinds(sends, "a") == ["term_opened", "frame"]
    assert payload(sends, "a") == b"hello"
    pane.ack("a", 1_000, 5)
    assert messages(panes.sent[-1], "a")[0]["type"] == "term_status"
    assert all(batch for batch in panes.sent)


def test_a_waiting_subscriber_gets_a_new_client_and_generation(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    big = b"x" * (terminal.RETAIN + 1)
    panes.sources[0].data(big)  # a never acks; the generation start is gone
    pane.open("late", "p-2", None)
    pane.tick()
    assert len(panes.sources) == 1  # not before REGEN_INTERVAL
    panes.clock.mono = 1.0
    panes.clock.wall = 9_000
    panes.log.clear()
    pane.tick()
    assert len(panes.sources) == 2
    old, new = panes.sources
    assert old.closed and new.started
    # The old client closes, the new generation's messages go out, then the new
    # client starts, so its first byte belongs to the new generation.
    assert panes.log == [("close", 1), ("send", 2), ("start", 2)]
    assert messages(panes.sent[-1], "a")[0]["reason"] == "cursor_expired"
    [opened] = messages(panes.sent[-1], "late")
    assert (opened["out_gen"], opened["mode"]) == (9_000, "seed")
    new.data(b"fresh")
    assert payload(panes.sent[-1], "late") == b"fresh"


def test_an_open_can_bring_the_new_generation_itself(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    panes.sources[0].data(b"x" * (terminal.RETAIN + 1))
    panes.clock.mono = 5.0
    pane.open("late", "p-2", None)
    assert len(panes.sources) == 2
    assert messages(panes.sent[-1], "late")[0]["type"] == "term_opened"


def test_resize_applies_to_the_window_the_client_and_the_subscribers(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    pane.resize(100, 30)
    assert panes.tmux.calls[-1] == ("resize", "@3", 100, 30)
    assert panes.sources[0].sizes == [(100, 30)]
    [status] = messages(panes.sent[-1], "a")
    assert (status["cols"], status["rows"]) == (100, 30)


@pytest.mark.parametrize(("cols", "rows"), [(0, 24), (80, 1001), (True, 24)])
def test_resize_out_of_range_touches_nothing(
    panes: Panes, loop: asyncio.AbstractEventLoop, cols: object, rows: object
) -> None:
    pane = panes.make(loop)
    pane.start()
    calls = list(panes.tmux.calls)
    with pytest.raises(ValueError):
        pane.resize(cols, rows)  # type: ignore[arg-type]
    assert panes.tmux.calls == calls
    assert panes.sources[0].sizes == []


def test_a_failed_window_resize_changes_nothing(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    sent = len(panes.sent)
    panes.tmux.resize_error = TmuxError("tmux resize-window exited 1")
    with pytest.raises(TmuxError):
        pane.resize(100, 30)
    assert (pane.session.cols, pane.session.rows) == (80, 24)
    assert panes.sources[0].sizes == []
    assert len(panes.sent) == sent


@pytest.mark.parametrize(
    "current",
    [
        TmuxError("tmux display-message exited 1"),
        identity(dead=True),
        identity(pane_pid=6000),
    ],
    ids=["gone", "dead", "another-process"],
)
def test_tick_ends_a_pane_that_is_gone_dead_or_replaced(
    panes: Panes, loop: asyncio.AbstractEventLoop, current: object
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    panes.tmux.current = current  # type: ignore[assignment]
    pane.tick()
    [status] = messages(panes.sent[-1], "a")
    assert (status["alive"], status["ended_at"]) == (False, "2026-12-10T06:30:00Z")
    count = len(panes.sent)
    pane.tick()
    assert len(panes.sent) == count


@pytest.mark.parametrize(
    "current",
    [
        TmuxError("tmux display-message exited 1"),
        identity(dead=True),
        identity(pane_pid=6000),
    ],
    ids=["gone", "dead", "another-process"],
)
def test_an_ended_pane_is_never_attached_again(
    panes: Panes, loop: asyncio.AbstractEventLoop, current: object
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    panes.sources[0].data(b"x" * (terminal.RETAIN + 1))  # a's cursor expires
    panes.tmux.current = current  # type: ignore[assignment]
    pane.tick()
    panes.sources[0].exit()
    count = len(panes.sent)
    for second in (1.0, 2.0, 10.0):
        panes.clock.mono = second
        pane.tick()
        pane.open("late", "p-2", None)
    assert len(panes.sources) == 1
    assert pane.session.alive is False
    assert all(
        message["type"] != "term_reset"
        for batch in panes.sent[count:]
        for message in messages(batch)
    )
    # The late subscriber is answered at once instead of waiting forever.
    late = [m for batch in panes.sent[count:] for m in messages(batch, "late")]
    assert late and all(m["type"] == "term_opened" for m in late)
    assert {(m["alive"], m["mode"], m["missed_before"]) for m in late} == {
        (False, "seed", True)
    }
    assert all(m["input"] == closed("instance_ended") for m in late)
    assert all(frames(batch, "late") == [] for batch in panes.sent[count:])


def test_a_pane_dead_at_start_is_never_attached_again(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    panes.tmux.current = identity(dead=True)
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    panes.sources[0].exit()
    panes.clock.mono = 5.0
    pane.tick()
    assert len(panes.sources) == 1


def test_tick_of_a_live_pane_sends_nothing(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    count = len(panes.sent)
    panes.tmux.current = identity(width=200)  # size is not identity
    panes.clock.mono = 10.0
    pane.tick()
    assert len(panes.sent) == count
    assert len(panes.sources) == 1


def test_a_client_that_exits_is_attached_again_in_a_new_generation(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    panes.sources[0].exit()
    pane.tick()
    assert len(panes.sources) == 1  # not before REGEN_INTERVAL
    panes.clock.mono = 1.0
    pane.tick()
    assert len(panes.sources) == 2 and panes.sources[1].started
    assert not panes.sources[0].closed  # it had already exited
    [reset] = messages(panes.sent[-1], "a")
    assert (reset["type"], reset["reason"]) == ("term_reset", "new_generation")


def test_no_client_is_attached_again_without_a_subscriber(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    panes.sources[0].exit()
    panes.clock.mono = 10.0
    pane.tick()
    assert len(panes.sources) == 1


def test_a_client_that_cannot_start_is_tried_again_later(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    panes.start_error = OSError(24, "Too many open files")
    pane = panes.make(loop)
    session = pane.start()
    assert session.alive
    pane.open("a", "p-1", None)
    panes.clock.mono = 0.5
    pane.tick()
    assert len(panes.sources) == 1
    panes.start_error = None
    panes.clock.mono = 1.0
    pane.tick()
    assert len(panes.sources) == 2 and panes.sources[1].started
    assert messages(panes.sent[-1], "a")[0]["reason"] == "new_generation"


def test_write_goes_to_the_attached_client(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    assert pane.write(b"ls\r") == 3
    panes.write_size = 1
    assert pane.write(b"ab") == 1
    assert panes.writes == [b"ls\r", b"ab"]


def test_write_without_a_client_is_an_os_error(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    panes.sources[0].exit()
    with pytest.raises(OSError):
        pane.write(b"x")
    assert panes.writes == []


def test_write_to_an_ended_pane_is_an_os_error(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    panes.tmux.current = identity(dead=True)
    pane = panes.make(loop)
    pane.start()
    with pytest.raises(OSError):
        pane.write(b"x")
    assert panes.writes == []


def test_close_and_stop(panes: Panes, loop: asyncio.AbstractEventLoop) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    pane.close("a")
    assert pane.session.subscriber_count == 0
    pane.stop()
    assert panes.sources[0].closed


def test_an_exited_client_waits_to_be_reaped_on_tick(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    assert pane.unreaped == 0
    first = panes.sources[0]
    first.exit()
    assert pane.unreaped == 1
    assert first.reaps == 0
    pane.tick()
    assert first.reaps == 1
    assert pane.unreaped == 1
    first.done = True
    pane.tick()
    assert first.reaps == 2
    assert pane.unreaped == 0
    pane.tick()
    assert first.reaps == 2
    assert not first.closed


def test_an_exited_client_that_is_replaced_is_still_reaped(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    panes.sources[0].exit()
    panes.clock.mono = 1.0
    pane.tick()
    assert len(panes.sources) == 2 and panes.sources[1].started
    assert pane.unreaped == 1
    panes.sources[0].done = True
    pane.tick()
    assert pane.unreaped == 0
    assert panes.sources[1].reaps == 0


def test_stop_closes_the_clients_left_to_reap(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    pane = panes.make(loop)
    pane.start()
    pane.open("a", "p-1", None)
    panes.sources[0].exit()
    panes.clock.mono = 1.0
    pane.tick()
    assert pane.unreaped == 1
    pane.stop()
    assert panes.sources[0].closed
    assert panes.sources[1].closed
    assert pane.unreaped == 0


def test_a_client_whose_child_setup_fails_is_tried_again_later(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    panes.start_error = subprocess.SubprocessError("Exception occurred in preexec_fn.")
    pane = panes.make(loop)
    session = pane.start()
    assert session.alive
    pane.open("a", "p-1", None)
    panes.clock.mono = 1.0
    pane.tick()
    assert len(panes.sources) == 2
    panes.start_error = None
    panes.clock.mono = 2.0
    pane.tick()
    assert len(panes.sources) == 3 and panes.sources[2].started
    assert messages(panes.sent[-1], "a")[0]["reason"] == "new_generation"


def test_any_other_start_failure_passes_on(
    panes: Panes, loop: asyncio.AbstractEventLoop
) -> None:
    error = ValueError("bad argument")
    panes.start_error = error
    pane = panes.make(loop)
    with pytest.raises(ValueError) as caught:
        pane.start()
    assert caught.value is error
