"""The workspace WebSocket codec (m-ws-websocket, technical design 4.15).

Client frames are built here by hand, masked as RFC 6455 requires, so that the
tests do not depend on the encoder under test. Server output is parsed by an
independent reader that also checks the server never masks.
"""

import ast
import base64
import hashlib
import inspect
import random
import struct
from collections.abc import Callable

import pytest

from rota.workspace import websocket as ws
from rota.workspace.websocket import (
    Close,
    Connection,
    ConnectionClosed,
    HandshakeError,
    Limits,
    Message,
    Opcode,
    Ping,
    Pong,
    ProtocolError,
    SendQueueFull,
)

MASK = b"\x37\xfa\x21\x3d"
KEY = "dGhlIHNhbXBsZSBub25jZQ=="


def client_frame(
    opcode: int,
    payload: bytes = b"",
    *,
    fin: bool = True,
    rsv: int = 0,
    masked: bool = True,
    length: int | None = None,
    length_form: str | None = None,
    mask: bytes = MASK,
) -> bytes:
    """Build one client frame.

    length and length_form ("7", "16" or "64") override the encoded length to
    produce invalid frames; by default the minimal form is used.
    """
    n = len(payload) if length is None else length
    form = length_form or ("7" if n <= 125 else "16" if n <= 0xFFFF else "64")
    head = bytes([(0x80 if fin else 0) | (rsv << 4) | opcode])
    mask_bit = 0x80 if masked else 0
    if form == "7":
        head += bytes([mask_bit | n])
    elif form == "16":
        head += bytes([mask_bit | 126]) + struct.pack("!H", n)
    else:
        head += bytes([mask_bit | 127]) + struct.pack("!Q", n)
    if not masked:
        return head + payload
    body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return head + mask + body


def close_payload(code: int, reason: bytes = b"") -> bytes:
    return struct.pack("!H", code) + reason


def server_frames(data: bytes) -> list[tuple[bool, int, bytes]]:
    """Parse server output; every frame must be unmasked with RSV 0."""
    frames = []
    i = 0
    while i < len(data):
        b0, b1 = data[i], data[i + 1]
        assert b0 & 0x70 == 0, "RSV bits set"
        assert b1 & 0x80 == 0, "server frame is masked"
        n = b1 & 0x7F
        i += 2
        if n == 126:
            (n,) = struct.unpack("!H", data[i : i + 2])
            assert n > 125, "16-bit length is not minimal"
            i += 2
        elif n == 127:
            (n,) = struct.unpack("!Q", data[i : i + 8])
            assert 0xFFFF < n < 1 << 63, "64-bit length is not minimal"
            i += 8
        fin, opcode = bool(b0 & 0x80), b0 & 0x0F
        if opcode >= 8:
            assert fin and n <= 125, "bad control frame"
        assert i + n <= len(data), "trailing partial frame"
        frames.append((fin, opcode, data[i : i + n]))
        i += n
    assert i == len(data), "trailing partial frame"
    return frames


def check_close_payload(payload: bytes) -> int | None:
    assert len(payload) != 1 and len(payload) <= 125, payload
    payload[2:].decode()  # the reason is valid UTF-8
    return struct.unpack("!H", payload[:2])[0] if payload else None


def queued_close_code(conn: Connection) -> int | None:
    """The code of the only frame queued, which must be one valid close frame."""
    frames = server_frames(conn.data_to_send())
    assert len(frames) == 1, frames
    fin, opcode, payload = frames[0]
    assert fin and opcode == Opcode.CLOSE, frames
    return check_close_payload(payload)


# --- handshake ---------------------------------------------------------------


def request_headers(**overrides: str | None) -> dict[str, str]:
    headers = {
        "Host": "host.example.ts.net:8443",
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Key": KEY,
        "Sec-WebSocket-Version": "13",
    }
    for name, value in overrides.items():
        name = name.replace("_", "-")
        if value is None:
            headers.pop(name)
        else:
            headers[name] = value
    return headers


KEY2 = base64.b64encode(bytes(range(16))).decode()


def independent_accept(key: str) -> str:
    digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode())
    return base64.b64encode(digest.digest()).decode()


def test_accept_key_matches_the_rfc_example() -> None:
    assert ws.accept_key(KEY) == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_accept_key_depends_on_the_key() -> None:
    assert ws.accept_key(KEY2) == independent_accept(KEY2)
    assert ws.accept_key(KEY2) != ws.accept_key(KEY)


def test_another_key_goes_through_the_whole_handshake() -> None:
    headers = request_headers(Sec_WebSocket_Key=KEY2)
    key = ws.check_handshake("GET", headers)
    assert key == KEY2
    assert ws.handshake_response(key) == (
        b"HTTP/1.1 101 Switching Protocols\r\n"
        b"Upgrade: websocket\r\n"
        b"Connection: Upgrade\r\n"
        + f"Sec-WebSocket-Accept: {independent_accept(KEY2)}\r\n".encode()
        + b"\r\n"
    )


def test_check_handshake_leaves_origin_and_extensions_alone() -> None:
    headers = request_headers(
        Origin="https://elsewhere.example",
        Sec_WebSocket_Extensions="permessage-deflate",
        Sec_WebSocket_Protocol="chat",
    )
    assert ws.check_handshake("GET", headers) == KEY


def test_check_handshake_returns_the_key() -> None:
    assert ws.check_handshake("GET", request_headers()) == KEY


def test_check_handshake_ignores_header_name_and_token_case() -> None:
    headers = {
        "upgrade": "WebSocket",
        "CONNECTION": "keep-alive, upgrade",
        "sec-websocket-key": KEY,
        "Sec-Websocket-Version": "13",
    }
    assert ws.check_handshake("GET", headers) == KEY


@pytest.mark.parametrize(
    ("method", "overrides"),
    [
        ("POST", {}),
        ("GET", {"Upgrade": None}),
        ("GET", {"Upgrade": "h2c"}),
        ("GET", {"Connection": None}),
        ("GET", {"Connection": "keep-alive"}),
        ("GET", {"Connection": "upgrades"}),
        ("GET", {"Sec_WebSocket_Key": None}),
        ("GET", {"Sec_WebSocket_Key": "not base64!"}),
        ("GET", {"Sec_WebSocket_Key": KEY[:4] + "!" + KEY[4:]}),
        ("GET", {"Sec_WebSocket_Key": KEY[:8] + " " + KEY[8:]}),
        ("GET", {"Sec_WebSocket_Key": base64.b64encode(b"x" * 15).decode()}),
        ("GET", {"Sec_WebSocket_Key": base64.b64encode(b"x" * 17).decode()}),
    ],
)
def test_check_handshake_refuses_a_bad_request_with_400(
    method: str, overrides: dict[str, str | None]
) -> None:
    with pytest.raises(HandshakeError) as info:
        ws.check_handshake(method, request_headers(**overrides))
    assert info.value.status == 400


@pytest.mark.parametrize("version", ["8", "14", None])
def test_check_handshake_refuses_another_version_with_426(version: str | None) -> None:
    with pytest.raises(HandshakeError) as info:
        ws.check_handshake("GET", request_headers(Sec_WebSocket_Version=version))
    assert info.value.status == 426


def test_handshake_response_is_exactly_the_four_lines() -> None:
    assert ws.handshake_response(KEY) == (
        b"HTTP/1.1 101 Switching Protocols\r\n"
        b"Upgrade: websocket\r\n"
        b"Connection: Upgrade\r\n"
        b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n"
        b"\r\n"
    )


# --- encode_frame ------------------------------------------------------------


@pytest.mark.parametrize(
    ("size", "head"),
    [
        (0, b"\x82\x00"),
        (125, b"\x82\x7d"),
        (126, b"\x82\x7e\x00\x7e"),
        (65535, b"\x82\x7e\xff\xff"),
        (65536, b"\x82\x7f\x00\x00\x00\x00\x00\x01\x00\x00"),
    ],
)
def test_encode_frame_uses_the_minimal_unmasked_length(size: int, head: bytes) -> None:
    payload = bytes(range(256)) * (size // 256) + bytes(range(size % 256))
    assert ws.encode_frame(Opcode.BINARY, payload) == head + payload


def test_encode_frame_clears_fin_for_a_fragment() -> None:
    assert ws.encode_frame(Opcode.TEXT, b"ab", fin=False) == b"\x01\x02ab"
    assert ws.encode_frame(Opcode.CONTINUATION, b"c") == b"\x80\x01c"


# --- receive -----------------------------------------------------------------


def test_a_new_connection_is_open_with_nothing_queued() -> None:
    conn = Connection()
    assert conn.state == "open"
    assert conn.pending == 0
    assert conn.data_to_send() == b""


def test_receive_decodes_text_and_binary_messages() -> None:
    conn = Connection()
    data = client_frame(Opcode.TEXT, "한글 hello".encode()) + client_frame(
        Opcode.BINARY, b"\x00\xff"
    )
    assert conn.receive(data) == [
        Message(Opcode.TEXT, "한글 hello"),
        Message(Opcode.BINARY, b"\x00\xff"),
    ]
    assert conn.data_to_send() == b""


def test_receive_joins_fragments_split_inside_a_utf8_character() -> None:
    raw = "가나".encode()  # 6 bytes; split after the first byte of 가
    conn = Connection()
    events = conn.receive(
        client_frame(Opcode.TEXT, raw[:1], fin=False)
        + client_frame(Opcode.CONTINUATION, raw[1:4], fin=False)
        + client_frame(Opcode.CONTINUATION, raw[4:])
    )
    assert events == [Message(Opcode.TEXT, "가나")]


MASKS = [b"\x00\x00\x00\x00", b"\xff\xff\xff\xff", b"\x01\x02\x03\x04", MASK]


def mixed_stream() -> tuple[bytes, list[ws.Event]]:
    """Frames whose masks all differ, so a decoder must read each frame's mask."""
    data = (
        client_frame(Opcode.TEXT, b'{"type":"hello"}', mask=MASKS[0])
        + client_frame(Opcode.BINARY, b"\x01\x02", fin=False, mask=MASKS[1])
        + client_frame(Opcode.PING, b"p1", mask=MASKS[2])
        + client_frame(Opcode.CONTINUATION, b"\x03" * 300, fin=False, mask=MASKS[3])
        + client_frame(Opcode.PONG, b"", mask=MASKS[1])
        + client_frame(Opcode.CONTINUATION, b"\x04", mask=MASKS[2])
        + client_frame(Opcode.TEXT, "끝".encode(), mask=MASKS[1])
    )
    events: list[ws.Event] = [
        Message(Opcode.TEXT, '{"type":"hello"}'),
        Ping(b"p1"),
        Pong(b""),
        Message(Opcode.BINARY, b"\x01\x02" + b"\x03" * 300 + b"\x04"),
        Message(Opcode.TEXT, "끝"),
    ]
    return data, events


def test_receive_accepts_control_frames_between_fragments() -> None:
    data, events = mixed_stream()
    conn = Connection()
    assert conn.receive(data) == events


def test_receive_gives_the_same_events_one_byte_at_a_time() -> None:
    data, events = mixed_stream()
    conn = Connection()
    got: list[ws.Event] = []
    for i in range(len(data)):
        got += conn.receive(data[i : i + 1])
    assert got == events


@pytest.mark.parametrize("mask", MASKS)
def test_receive_unmasks_with_the_mask_in_the_frame(mask: bytes) -> None:
    conn = Connection()
    payload = bytes(range(10))
    assert conn.receive(client_frame(Opcode.BINARY, payload, mask=mask)) == [
        Message(Opcode.BINARY, payload)
    ]


def test_receive_returns_each_event_in_the_call_that_completes_it() -> None:
    first = client_frame(Opcode.TEXT, b"one")
    second = client_frame(Opcode.BINARY, b"two", mask=MASKS[2])
    conn = Connection()
    assert conn.receive(first + second[:5]) == [Message(Opcode.TEXT, "one")]
    assert conn.receive(b"") == []
    assert conn.receive(second[5:]) == [Message(Opcode.BINARY, b"two")]
    assert conn.receive(b"") == []


@pytest.mark.parametrize("size", [65535, 65536, 262144])
def test_receive_accepts_16_and_64_bit_lengths_up_to_the_default_limit(
    size: int,
) -> None:
    payload = bytes(range(256)) * (size // 256) + bytes(range(size % 256))
    data = client_frame(Opcode.BINARY, payload, mask=MASKS[2])
    header = 2 + (2 if size <= 0xFFFF else 8) + 4
    for cut in range(1, header + 2):
        conn = Connection()
        assert conn.receive(data[:cut]) == []
        assert conn.receive(data[cut:]) == [Message(Opcode.BINARY, payload)]
        assert conn.data_to_send() == b""


def test_empty_messages_and_an_empty_last_fragment_are_delivered() -> None:
    conn = Connection()
    events = conn.receive(
        client_frame(Opcode.TEXT)
        + client_frame(Opcode.BINARY)
        + client_frame(Opcode.TEXT, b"ab", fin=False)
        + client_frame(Opcode.CONTINUATION)
    )
    assert events == [
        Message(Opcode.TEXT, ""),
        Message(Opcode.BINARY, b""),
        Message(Opcode.TEXT, "ab"),
    ]


def test_connections_do_not_share_state() -> None:
    a, b = Connection(), Connection()
    assert a.receive(client_frame(Opcode.TEXT, b"a", fin=False)) == []
    assert b.receive(client_frame(Opcode.TEXT, b"b")) == [Message(Opcode.TEXT, "b")]
    b.send_binary(b"x")
    assert a.pending == 0
    assert a.receive(client_frame(Opcode.CONTINUATION, b"c")) == [
        Message(Opcode.TEXT, "ac")
    ]


@pytest.mark.parametrize("seed", range(20))
def test_receive_gives_the_same_events_for_any_split(seed: int) -> None:
    data, events = mixed_stream()
    rng = random.Random(seed)
    cuts = sorted(rng.sample(range(1, len(data)), 8))
    conn = Connection()
    got: list[ws.Event] = []
    for start, end in zip([0, *cuts], [*cuts, len(data)], strict=True):
        got += conn.receive(data[start:end])
    assert got == events


def test_ping_queues_a_pong_with_the_same_payload() -> None:
    conn = Connection()
    assert conn.receive(client_frame(Opcode.PING, b"abc")) == [Ping(b"abc")]
    assert server_frames(conn.data_to_send()) == [(True, Opcode.PONG, b"abc")]


def test_several_pings_queue_their_pongs_in_order() -> None:
    conn = Connection()
    conn.send_binary(b"d")
    events = conn.receive(
        client_frame(Opcode.PING, b"1")
        + client_frame(Opcode.PING, b"22", mask=MASKS[1])
        + client_frame(Opcode.PING, b"x" * 125, mask=MASKS[2])
    )
    assert events == [Ping(b"1"), Ping(b"22"), Ping(b"x" * 125)]
    assert conn.pending == 3 + 3 + 4 + 127
    assert server_frames(conn.data_to_send()) == [
        (True, Opcode.BINARY, b"d"),
        (True, Opcode.PONG, b"1"),
        (True, Opcode.PONG, b"22"),
        (True, Opcode.PONG, b"x" * 125),
    ]


def test_a_pong_that_does_not_fit_the_send_queue_is_dropped() -> None:
    conn = Connection(Limits(max_send_queue=10))
    events = conn.receive(
        client_frame(Opcode.PING, b"abc")  # PONG of 5 bytes fits
        + client_frame(Opcode.PING, b"abc")  # 10 bytes, exactly the limit
        + client_frame(Opcode.PING, b"d")  # 3 more would pass it
    )
    assert events == [Ping(b"abc"), Ping(b"abc"), Ping(b"d")]
    assert conn.state == "open"
    assert conn.pending == 10
    assert server_frames(conn.data_to_send()) == [
        (True, Opcode.PONG, b"abc"),
        (True, Opcode.PONG, b"abc"),
    ]


def test_a_pong_never_displaces_queued_data() -> None:
    conn = Connection(Limits(max_send_queue=12))
    conn.send_binary(b"x" * 10)  # 12 bytes, the queue is full
    for _ in range(3):
        assert conn.receive(client_frame(Opcode.PING, b"p")) == [Ping(b"p")]
    assert conn.pending == 12
    assert server_frames(conn.data_to_send()) == [(True, Opcode.BINARY, b"x" * 10)]
    assert conn.state == "open"


def test_pong_queues_nothing() -> None:
    conn = Connection()
    assert conn.receive(client_frame(Opcode.PONG, b"x")) == [Pong(b"x")]
    assert conn.data_to_send() == b""


def test_a_client_close_is_echoed_with_its_code() -> None:
    conn = Connection()
    events = conn.receive(client_frame(Opcode.CLOSE, close_payload(1000, b"bye")))
    assert events == [Close(1000, "bye")]
    assert conn.state == "closed"
    assert queued_close_code(conn) == 1000


def test_an_empty_close_is_echoed_empty() -> None:
    conn = Connection()
    assert conn.receive(client_frame(Opcode.CLOSE)) == [Close(None, "")]
    assert conn.state == "closed"
    assert queued_close_code(conn) is None


def test_bytes_after_a_close_frame_are_ignored() -> None:
    conn = Connection()
    events = conn.receive(
        client_frame(Opcode.CLOSE, close_payload(1001))
        + client_frame(Opcode.TEXT, b"late")
        + b"\xff\xff garbage"
    )
    assert events == [Close(1001, "")]
    assert conn.receive(client_frame(Opcode.TEXT, b"later")) == []
    assert conn.state == "closed"


def test_the_close_answer_to_our_close_queues_nothing_more() -> None:
    conn = Connection()
    conn.close(1000)
    assert conn.state == "closing"
    assert queued_close_code(conn) == 1000
    assert conn.receive(client_frame(Opcode.CLOSE, close_payload(1000))) == [
        Close(1000, "")
    ]
    assert conn.state == "closed"
    assert conn.data_to_send() == b""


def test_a_ping_while_closing_still_gets_a_pong() -> None:
    """RFC 6455 5.5.2: only a received close frame ends the duty to answer."""
    conn = Connection()
    conn.close(1000)
    assert conn.receive(client_frame(Opcode.PING, b"x")) == [Ping(b"x")]
    assert conn.state == "closing"
    assert server_frames(conn.data_to_send()) == [
        (True, Opcode.CLOSE, close_payload(1000)),
        (True, Opcode.PONG, b"x"),
    ]


def test_a_client_close_while_closing_keeps_our_one_close() -> None:
    conn = Connection()
    conn.close(4000, "회수")
    assert conn.receive(client_frame(Opcode.CLOSE, close_payload(1000))) == [
        Close(1000, "")
    ]
    assert conn.state == "closed"
    assert server_frames(conn.data_to_send()) == [
        (True, Opcode.CLOSE, close_payload(4000, "회수".encode()))
    ]


def test_a_closed_connection_ignores_pings_and_garbage() -> None:
    conn = Connection()
    conn.receive(client_frame(Opcode.CLOSE, close_payload(1000)))
    conn.data_to_send()
    assert conn.receive(client_frame(Opcode.PING, b"x")) == []
    assert conn.receive(b"\xff\xff\xff") == []
    assert conn.pending == 0
    assert conn.state == "closed"


RECEIVABLE_CODES = [
    1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010,
    1011, 1012, 1013, 1014, 3000, 3999, 4000, 4999,
]  # fmt: skip


@pytest.mark.parametrize("code", RECEIVABLE_CODES)
def test_a_close_with_a_receivable_code_is_accepted_and_echoed(code: int) -> None:
    conn = Connection()
    assert conn.receive(client_frame(Opcode.CLOSE, close_payload(code))) == [
        Close(code, "")
    ]
    assert conn.state == "closed"
    assert queued_close_code(conn) == code


def test_control_frames_of_125_bytes_are_accepted() -> None:
    conn = Connection()
    assert conn.receive(
        client_frame(Opcode.PING, b"p" * 125)
        + client_frame(Opcode.PONG, b"q" * 125)
        + client_frame(Opcode.CLOSE, close_payload(1000, b"r" * 123))
    ) == [Ping(b"p" * 125), Pong(b"q" * 125), Close(1000, "r" * 123)]


# --- frame violations --------------------------------------------------------

VIOLATIONS = {
    "unmasked": client_frame(Opcode.TEXT, b"hi", masked=False),
    "rsv1": client_frame(Opcode.TEXT, b"hi", rsv=4),
    "rsv2": client_frame(Opcode.TEXT, b"hi", rsv=2),
    "rsv3": client_frame(Opcode.TEXT, b"hi", rsv=1),
    "rsv_on_ping": client_frame(Opcode.PING, b"hi", rsv=4),
    "opcode_3": client_frame(3, b"hi"),
    "opcode_4": client_frame(4, b"hi"),
    "opcode_5": client_frame(5, b"hi"),
    "opcode_6": client_frame(6, b"hi"),
    "opcode_7": client_frame(7, b"hi"),
    "opcode_b": client_frame(0xB, b"hi"),
    "opcode_c": client_frame(0xC, b"hi"),
    "opcode_d": client_frame(0xD, b"hi"),
    "opcode_e": client_frame(0xE, b"hi"),
    "opcode_f": client_frame(0xF, b"hi"),
    "ping_126": client_frame(Opcode.PING, b"x" * 126),
    "pong_126": client_frame(Opcode.PONG, b"x" * 126),
    "close_126": client_frame(Opcode.CLOSE, close_payload(1000, b"x" * 124)),
    "ping_fragmented": client_frame(Opcode.PING, b"x", fin=False),
    "pong_fragmented": client_frame(Opcode.PONG, b"x", fin=False),
    "close_fragmented": client_frame(Opcode.CLOSE, close_payload(1000), fin=False),
    "length_16_for_5": client_frame(Opcode.TEXT, b"hello", length_form="16"),
    "length_64_for_200": client_frame(Opcode.BINARY, b"x" * 200, length_form="64"),
    "length_64_msb": client_frame(Opcode.BINARY, length=1 << 63, length_form="64"),
    "lone_continuation": client_frame(Opcode.CONTINUATION, b"x"),
    "text_inside_fragments": client_frame(Opcode.TEXT, b"a", fin=False)
    + client_frame(Opcode.TEXT, b"b"),
    "binary_inside_fragments": client_frame(Opcode.BINARY, b"a", fin=False)
    + client_frame(Opcode.BINARY, b"b"),
    "binary_inside_text_fragments": client_frame(Opcode.TEXT, b"a", fin=False)
    + client_frame(Opcode.BINARY, b"b"),
    "text_inside_binary_fragments": client_frame(Opcode.BINARY, b"a", fin=False)
    + client_frame(Opcode.TEXT, b"b"),
    "bad_utf8": client_frame(Opcode.TEXT, b"\xff"),
    "truncated_utf8": client_frame(Opcode.TEXT, "가".encode()[:2]),
    "bad_utf8_in_last_fragment": client_frame(Opcode.TEXT, b"ok", fin=False)
    + client_frame(Opcode.CONTINUATION, b"\xff"),
    "truncated_utf8_at_message_end": client_frame(
        Opcode.TEXT, "가".encode()[:2], fin=False
    )
    + client_frame(Opcode.CONTINUATION),
    "close_one_byte": client_frame(Opcode.CLOSE, b"\x03"),
    "close_999": client_frame(Opcode.CLOSE, close_payload(999)),
    "close_1004": client_frame(Opcode.CLOSE, close_payload(1004)),
    "close_1005": client_frame(Opcode.CLOSE, close_payload(1005)),
    "close_1006": client_frame(Opcode.CLOSE, close_payload(1006)),
    "close_1015": client_frame(Opcode.CLOSE, close_payload(1015)),
    "close_1016": client_frame(Opcode.CLOSE, close_payload(1016)),
    "close_2000": client_frame(Opcode.CLOSE, close_payload(2000)),
    "close_2999": client_frame(Opcode.CLOSE, close_payload(2999)),
    "close_5000": client_frame(Opcode.CLOSE, close_payload(5000)),
    "close_bad_reason": client_frame(Opcode.CLOSE, close_payload(1000, b"\xc3")),
}


@pytest.mark.parametrize("name", sorted(VIOLATIONS))
def test_a_frame_violation_closes_with_4003(name: str) -> None:
    conn = Connection()
    with pytest.raises(ProtocolError) as info:
        conn.receive(VIOLATIONS[name])
    assert info.value.close_code == 4003
    assert conn.state == "closed"
    assert queued_close_code(conn) == 4003
    assert conn.receive(client_frame(Opcode.TEXT, b"after")) == []
    assert conn.data_to_send() == b""


def test_a_violation_after_a_good_frame_in_one_call_still_raises() -> None:
    conn = Connection()
    with pytest.raises(ProtocolError):
        conn.receive(client_frame(Opcode.TEXT, b"ok") + client_frame(3, b"bad"))
    assert queued_close_code(conn) == 4003


def test_a_violation_while_closing_queues_no_second_close() -> None:
    conn = Connection()
    conn.close(1000)
    with pytest.raises(ProtocolError):
        conn.receive(client_frame(3, b"bad"))
    assert conn.state == "closed"
    assert queued_close_code(conn) == 1000


def test_a_violation_with_a_full_send_queue_still_queues_the_close() -> None:
    conn = Connection(Limits(max_send_queue=12))
    conn.send_binary(b"x" * 10)
    with pytest.raises(ProtocolError):
        conn.receive(client_frame(3, b"bad"))
    assert conn.state == "closed"
    assert server_frames(conn.data_to_send()) == [
        (True, Opcode.BINARY, b"x" * 10),
        (True, Opcode.CLOSE, close_payload(4003)),
    ]


def frame_header(opcode: int, n: int, *, fin: bool = True) -> bytes:
    """The header and mask of a client frame, without its payload."""
    return client_frame(opcode, b"\x00" * n, fin=fin)[: -n or None]


def test_an_oversized_frame_is_refused_from_its_header_alone() -> None:
    conn = Connection(Limits(max_frame=10))
    with pytest.raises(ProtocolError):
        conn.receive(frame_header(Opcode.BINARY, 11))
    assert queued_close_code(conn) == 4003


def test_a_huge_declared_length_is_refused_before_its_payload() -> None:
    conn = Connection()
    with pytest.raises(ProtocolError):
        conn.receive(b"\x82\xff" + struct.pack("!Q", 1 << 40) + MASK)
    assert queued_close_code(conn) == 4003


@pytest.mark.parametrize("opcode", [Opcode.PING, Opcode.PONG, Opcode.CLOSE])
def test_an_oversized_control_frame_is_refused_from_its_header_alone(
    opcode: Opcode,
) -> None:
    conn = Connection()
    with pytest.raises(ProtocolError):
        conn.receive(frame_header(opcode, 126))
    assert queued_close_code(conn) == 4003


@pytest.mark.parametrize("opcode", [Opcode.TEXT, Opcode.BINARY])
def test_a_single_frame_over_max_message_is_refused_from_its_header(
    opcode: Opcode,
) -> None:
    conn = Connection(Limits(max_frame=10, max_message=4))
    with pytest.raises(ProtocolError):
        conn.receive(frame_header(opcode, 5))
    assert queued_close_code(conn) == 4003


def test_a_single_frame_of_exactly_max_message_is_accepted() -> None:
    conn = Connection(Limits(max_frame=10, max_message=4))
    assert conn.receive(client_frame(Opcode.TEXT, b"abcd")) == [
        Message(Opcode.TEXT, "abcd")
    ]


def test_the_message_size_and_fragment_count_restart_with_each_message() -> None:
    conn = Connection(Limits(max_frame=10, max_message=4, max_fragments=2))
    one_message = client_frame(Opcode.BINARY, b"ab", fin=False) + client_frame(
        Opcode.CONTINUATION, b"cd"
    )
    for _ in range(3):
        assert conn.receive(one_message) == [Message(Opcode.BINARY, b"abcd")]


def test_an_empty_continuation_counts_as_a_fragment() -> None:
    conn = Connection(Limits(max_fragments=2))
    with pytest.raises(ProtocolError):
        conn.receive(
            client_frame(Opcode.TEXT, b"a", fin=False)
            + client_frame(Opcode.CONTINUATION, fin=False)
            + client_frame(Opcode.CONTINUATION)
        )
    assert queued_close_code(conn) == 4003


def test_a_frame_of_exactly_max_frame_is_accepted() -> None:
    conn = Connection(Limits(max_frame=10, max_message=10))
    assert conn.receive(client_frame(Opcode.BINARY, b"x" * 10)) == [
        Message(Opcode.BINARY, b"x" * 10)
    ]


def test_an_oversized_message_is_refused_at_the_fragment_that_passes_it() -> None:
    conn = Connection(Limits(max_frame=10, max_message=10))
    assert conn.receive(client_frame(Opcode.BINARY, b"x" * 6, fin=False)) == []
    with pytest.raises(ProtocolError):
        conn.receive(frame_header(Opcode.CONTINUATION, 6))
    assert queued_close_code(conn) == 4003


def test_a_message_of_exactly_max_message_is_accepted() -> None:
    conn = Connection(Limits(max_frame=10, max_message=12))
    events = conn.receive(
        client_frame(Opcode.BINARY, b"x" * 6, fin=False)
        + client_frame(Opcode.CONTINUATION, b"y" * 6)
    )
    assert events == [Message(Opcode.BINARY, b"x" * 6 + b"y" * 6)]


def test_too_many_fragments_are_refused() -> None:
    conn = Connection(Limits(max_fragments=2))
    assert (
        conn.receive(
            client_frame(Opcode.TEXT, b"a", fin=False)
            + client_frame(Opcode.CONTINUATION, b"b", fin=False)
        )
        == []
    )
    with pytest.raises(ProtocolError):
        conn.receive(client_frame(Opcode.CONTINUATION, b"c"))
    assert queued_close_code(conn) == 4003


def test_exactly_max_fragments_are_accepted() -> None:
    conn = Connection(Limits(max_fragments=2))
    events = conn.receive(
        client_frame(Opcode.TEXT, b"a", fin=False)
        + client_frame(Opcode.CONTINUATION, b"b")
    )
    assert events == [Message(Opcode.TEXT, "ab")]


def test_control_frames_do_not_count_as_fragments_or_message_bytes() -> None:
    conn = Connection(Limits(max_frame=10, max_message=4, max_fragments=2))
    events = conn.receive(
        client_frame(Opcode.BINARY, b"ab", fin=False)
        + client_frame(Opcode.PING, b"123456789")
        + client_frame(Opcode.PING, b"x")
        + client_frame(Opcode.CONTINUATION, b"cd")
    )
    assert events == [Ping(b"123456789"), Ping(b"x"), Message(Opcode.BINARY, b"abcd")]


def test_the_default_limits() -> None:
    assert (
        ws.DEFAULT_LIMITS
        == Limits()
        == Limits(
            max_frame=262144,
            max_message=262144,
            max_fragments=64,
            max_send_queue=4194304,
        )
    )


# --- send --------------------------------------------------------------------


def test_send_queues_one_unmasked_frame_per_message_in_order() -> None:
    conn = Connection()
    conn.send_text("한글")
    conn.send_binary(b"\x00\x01")
    data = conn.data_to_send()
    assert server_frames(data) == [
        (True, Opcode.TEXT, "한글".encode()),
        (True, Opcode.BINARY, b"\x00\x01"),
    ]
    assert conn.pending == 0
    assert conn.data_to_send() == b""


def test_pending_counts_the_queued_bytes() -> None:
    conn = Connection()
    conn.send_binary(b"x" * 200)
    assert conn.pending == 4 + 200
    conn.send_text("a")
    assert conn.pending == 204 + 3
    assert len(conn.data_to_send()) == 207
    assert conn.pending == 0


def test_a_full_send_queue_refuses_the_message_and_queues_nothing() -> None:
    conn = Connection(Limits(max_send_queue=24))
    conn.send_binary(b"x" * 10)  # 12 bytes
    with pytest.raises(SendQueueFull):
        conn.send_binary(b"y" * 11)  # 13 bytes would make 25
    assert conn.pending == 12
    assert conn.state == "open"
    conn.send_binary(b"z" * 10)  # exactly 24
    assert conn.pending == 24
    assert server_frames(conn.data_to_send()) == [
        (True, Opcode.BINARY, b"x" * 10),
        (True, Opcode.BINARY, b"z" * 10),
    ]


def test_the_send_queue_limit_counts_utf8_bytes_and_the_frame_header() -> None:
    conn = Connection(Limits(max_send_queue=7))
    with pytest.raises(SendQueueFull):
        conn.send_text("가가")  # 2 header + 6 bytes = 8
    assert conn.pending == 0
    exact = Connection(Limits(max_send_queue=8))
    exact.send_text("가가")
    assert exact.pending == 8


def test_a_refused_text_leaves_the_queue_as_it_was() -> None:
    conn = Connection(Limits(max_send_queue=9))
    conn.send_binary(b"xyz")  # 5 bytes
    with pytest.raises(SendQueueFull):
        conn.send_text("가")  # 5 more would make 10
    assert conn.pending == 5
    assert conn.state == "open"
    assert server_frames(conn.data_to_send()) == [(True, Opcode.BINARY, b"xyz")]


def test_close_is_queued_even_when_the_send_queue_is_full() -> None:
    conn = Connection(Limits(max_send_queue=12))
    conn.send_binary(b"x" * 10)
    with pytest.raises(SendQueueFull):
        conn.send_binary(b"y")
    conn.close(ws.CLOSE_SEND_QUEUE)
    assert server_frames(conn.data_to_send()) == [
        (True, Opcode.BINARY, b"x" * 10),
        (True, Opcode.CLOSE, close_payload(4002)),
    ]


def test_close_sends_code_and_reason() -> None:
    conn = Connection()
    conn.close(4000, "기기 회수")
    assert server_frames(conn.data_to_send()) == [
        (True, Opcode.CLOSE, close_payload(4000, "기기 회수".encode()))
    ]


def test_a_reason_of_123_bytes_is_accepted() -> None:
    conn = Connection()
    conn.close(1000, "가" * 41)
    assert conn.state == "closing"
    frames = server_frames(conn.data_to_send())
    assert frames == [(True, Opcode.CLOSE, close_payload(1000, ("가" * 41).encode()))]
    assert len(frames[0][2]) == 125


SENDABLE_CODES = [
    1000, 1001, 1002, 1003, 1007, 1008, 1009,
    1011, 1012, 1013, 1014, 3000, 3999, 4000, 4999,
]  # fmt: skip


@pytest.mark.parametrize("code", SENDABLE_CODES)
def test_close_sends_every_sendable_code(code: int) -> None:
    conn = Connection()
    conn.close(code)
    assert conn.state == "closing"
    assert queued_close_code(conn) == code


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (0, ""),
        (999, ""),
        (1004, ""),
        (1005, ""),
        (1006, ""),
        (1010, ""),
        (1015, ""),
        (1016, ""),
        (2000, ""),
        (2999, ""),
        (5000, ""),
        (1000, "가" * 41 + "a"),
    ],
)
def test_close_refuses_a_bad_code_or_long_reason(code: int, reason: str) -> None:
    conn = Connection()
    conn.send_binary(b"kept")
    with pytest.raises(ValueError):
        conn.close(code, reason)
    assert conn.state == "open"
    assert conn.pending == 6
    assert server_frames(conn.data_to_send()) == [(True, Opcode.BINARY, b"kept")]


def closing_by_us() -> Connection:
    conn = Connection()
    conn.close(1000)
    return conn


def closed_by_handshake() -> Connection:
    conn = closing_by_us()
    conn.receive(client_frame(Opcode.CLOSE, close_payload(1000)))
    return conn


def closed_by_client() -> Connection:
    conn = Connection()
    conn.receive(client_frame(Opcode.CLOSE, close_payload(1001)))
    return conn


def closed_by_violation() -> Connection:
    conn = Connection()
    with pytest.raises(ProtocolError):
        conn.receive(client_frame(3))
    return conn


@pytest.mark.parametrize(
    "make", [closing_by_us, closed_by_handshake, closed_by_client, closed_by_violation]
)
@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.send_text("x"),
        lambda c: c.send_binary(b"x"),
        lambda c: c.close(1000),
    ],
    ids=["send_text", "send_binary", "close"],
)
def test_send_and_close_after_open_raise_connection_closed(
    make: Callable[[], Connection], call: Callable[[Connection], object]
) -> None:
    conn = make()
    state, queued = conn.state, conn.pending
    with pytest.raises(ConnectionClosed):
        call(conn)
    assert (conn.state, conn.pending) == (state, queued)


def test_workspace_close_codes() -> None:
    assert (
        ws.CLOSE_REVOKED,
        ws.CLOSE_MAJOR_MISMATCH,
        ws.CLOSE_SEND_QUEUE,
        ws.CLOSE_FRAME_VIOLATION,
    ) == (4000, 4001, 4002, 4003)
    assert ProtocolError.close_code == 4003


IO_MODULES = {
    "_thread", "asyncio", "datetime", "multiprocessing", "os", "select",
    "selectors", "signal", "socket", "ssl", "subprocess", "threading", "time",
}  # fmt: skip


def test_the_codec_imports_no_io_thread_or_clock_module() -> None:
    tree = ast.parse(inspect.getsource(ws))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & IO_MODULES
