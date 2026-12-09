"""RFC 6455 WebSocket codec for the workspace server (technical design 4.15).

Sans-IO: no sockets, threads or clocks. The server feeds received bytes to
Connection.receive and writes what Connection.data_to_send returns. The
module enforces the frame, message, fragment and send queue limits and the
close handshake; Origin and device checks belong to auth.py.
"""

import base64
import hashlib
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from enum import IntEnum

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Workspace close codes (technical design 4.15, close code table).
CLOSE_REVOKED = 4000
CLOSE_MAJOR_MISMATCH = 4001
CLOSE_SEND_QUEUE = 4002
CLOSE_FRAME_VIOLATION = 4003


class Opcode(IntEnum):
    CONTINUATION = 0x0
    TEXT = 0x1
    BINARY = 0x2
    CLOSE = 0x8
    PING = 0x9
    PONG = 0xA


@dataclass(frozen=True)
class Limits:
    """Upper bounds of one connection, in bytes except max_fragments."""

    max_frame: int = 262144
    max_message: int = 262144
    max_fragments: int = 64
    max_send_queue: int = 4194304


DEFAULT_LIMITS = Limits()


@dataclass(frozen=True)
class Message:
    opcode: Opcode
    data: str | bytes


@dataclass(frozen=True)
class Ping:
    data: bytes


@dataclass(frozen=True)
class Pong:
    data: bytes


@dataclass(frozen=True)
class Close:
    code: int | None
    reason: str


type Event = Message | Ping | Pong | Close


class HandshakeError(Exception):
    """The upgrade request is refused with HTTP status `status`."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class ProtocolError(Exception):
    """A frame violation. A close frame with close_code is already queued."""

    close_code = CLOSE_FRAME_VIOLATION


class SendQueueFull(Exception):
    """Queuing the message would pass Limits.max_send_queue; nothing was queued."""


class ConnectionClosed(Exception):
    """The connection no longer accepts this operation."""


_CONTROL_MAX = 125
_REASON_MAX = 123
_DATA_OPCODES = frozenset({Opcode.TEXT, Opcode.BINARY})
_KNOWN_OPCODES = frozenset(int(op) for op in Opcode)


def _receivable_code(code: int) -> bool:
    return 1000 <= code <= 1003 or 1007 <= code <= 1014 or 3000 <= code <= 4999


def _sendable_code(code: int) -> bool:
    return code != 1010 and _receivable_code(code)


def accept_key(key: str) -> str:
    digest = hashlib.sha1((key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def check_handshake(method: str, headers: Mapping[str, str]) -> str:
    lowered = {name.lower(): value for name, value in headers.items()}
    if method != "GET":
        raise HandshakeError(400, "method is not GET")
    if lowered.get("upgrade", "").strip().lower() != "websocket":
        raise HandshakeError(400, "Upgrade is not websocket")
    tokens = {t.strip().lower() for t in lowered.get("connection", "").split(",")}
    if "upgrade" not in tokens:
        raise HandshakeError(400, "Connection has no upgrade token")
    key = lowered.get("sec-websocket-key")
    if key is None:
        raise HandshakeError(400, "Sec-WebSocket-Key is missing")
    try:
        raw = base64.b64decode(key, validate=True)
    except ValueError:  # binascii.Error is a ValueError
        raise HandshakeError(400, "Sec-WebSocket-Key is not base64") from None
    if len(raw) != 16:
        raise HandshakeError(400, "Sec-WebSocket-Key is not 16 bytes")
    if lowered.get("sec-websocket-version", "").strip() != "13":
        raise HandshakeError(426, "Sec-WebSocket-Version is not 13")
    return key


def handshake_response(key: str) -> bytes:
    return (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept_key(key)}\r\n"
        "\r\n"
    ).encode("ascii")


def encode_frame(opcode: Opcode, payload: bytes, *, fin: bool = True) -> bytes:
    head = bytes([(0x80 if fin else 0) | int(opcode)])
    n = len(payload)
    if n <= 125:
        head += bytes([n])
    elif n <= 0xFFFF:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + bytes(payload)


def _close_payload(code: int | None, reason: bytes = b"") -> bytes:
    if code is None:
        return b""
    return struct.pack("!H", code) + reason


def _unmask(data: bytes, mask: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return b""
    key = (mask * (n // 4 + 1))[:n]
    value = int.from_bytes(data, "big") ^ int.from_bytes(key, "big")
    return value.to_bytes(n, "big")


class Connection:
    def __init__(self, limits: Limits = DEFAULT_LIMITS) -> None:
        self._limits = limits
        self._state = "open"
        self._buffer = bytearray()
        self._queue: list[bytes] = []
        self._pending = 0
        # The fragmented message in progress: its opcode, parts and size.
        self._message_opcode: Opcode | None = None
        self._parts: list[bytes] = []
        self._message_size = 0

    @property
    def state(self) -> str:
        return self._state

    @property
    def pending(self) -> int:
        return self._pending

    def _enqueue(self, frame: bytes) -> None:
        self._queue.append(frame)
        self._pending += len(frame)

    def _fail(self) -> ProtocolError:
        if self._state == "open":
            self._enqueue(
                encode_frame(Opcode.CLOSE, _close_payload(CLOSE_FRAME_VIOLATION))
            )
        self._state = "closed"
        self._buffer.clear()
        self._parts = []
        self._message_opcode = None
        return ProtocolError("frame violation")

    def receive(self, data: bytes) -> list[Event]:
        if self._state == "closed":
            return []
        self._buffer += data
        events: list[Event] = []
        while self._state != "closed":
            frame = self._next_frame()
            if frame is None:
                break
            fin, opcode, payload = frame
            event = self._handle(fin, opcode, payload)
            if event is not None:
                events.append(event)
        return events

    def _next_frame(self) -> tuple[bool, Opcode, bytes] | None:
        """Parse one complete frame from the buffer, or None if more is needed.

        Every check that the bytes so far allow runs before waiting for more.
        """
        buf = self._buffer
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        raw_opcode = b0 & 0x0F
        if b0 & 0x70:
            raise self._fail()
        if not b1 & 0x80:
            raise self._fail()
        if raw_opcode not in _KNOWN_OPCODES:
            raise self._fail()
        opcode = Opcode(raw_opcode)
        control = opcode >= 0x8
        short = b1 & 0x7F
        if control:
            if not fin or short > _CONTROL_MAX:
                raise self._fail()
        elif opcode == Opcode.CONTINUATION:
            if self._message_opcode is None:
                raise self._fail()
        elif self._message_opcode is not None:
            raise self._fail()

        if short == 126:
            offset = 4
            if len(buf) < offset:
                return None
            (n,) = struct.unpack_from("!H", buf, 2)
            if n <= 125:
                raise self._fail()
        elif short == 127:
            offset = 10
            if len(buf) < offset:
                return None
            (n,) = struct.unpack_from("!Q", buf, 2)
            if n >> 63 or n <= 0xFFFF:
                raise self._fail()
        else:
            offset = 2
            n = short

        if not control:
            limits = self._limits
            if n > limits.max_frame:
                raise self._fail()
            if opcode == Opcode.CONTINUATION:
                size, count = self._message_size + n, len(self._parts) + 1
            else:
                size, count = n, 1
            if size > limits.max_message or count > limits.max_fragments:
                raise self._fail()

        end = offset + 4 + n
        if len(buf) < end:
            return None
        mask = bytes(buf[offset : offset + 4])
        payload = _unmask(bytes(buf[offset + 4 : end]), mask)
        del buf[:end]
        return fin, opcode, payload

    def _handle(self, fin: bool, opcode: Opcode, payload: bytes) -> Event | None:
        if opcode == Opcode.PING:
            pong = encode_frame(Opcode.PONG, payload)
            if self._pending + len(pong) <= self._limits.max_send_queue:
                self._enqueue(pong)
            return Ping(payload)
        if opcode == Opcode.PONG:
            return Pong(payload)
        if opcode == Opcode.CLOSE:
            return self._handle_close(payload)

        if opcode != Opcode.CONTINUATION:
            self._message_opcode = opcode
            self._parts = []
            self._message_size = 0
        self._parts.append(payload)
        self._message_size += len(payload)
        if not fin:
            return None
        message_opcode = self._message_opcode
        body = b"".join(self._parts)
        self._message_opcode = None
        self._parts = []
        self._message_size = 0
        if message_opcode == Opcode.TEXT:
            try:
                return Message(Opcode.TEXT, body.decode("utf-8"))
            except UnicodeDecodeError:
                raise self._fail() from None
        return Message(Opcode.BINARY, body)

    def _handle_close(self, payload: bytes) -> Close:
        if len(payload) == 1:
            raise self._fail()
        code: int | None = None
        reason = ""
        if payload:
            (code,) = struct.unpack("!H", payload[:2])
            if not _receivable_code(code):
                raise self._fail()
            try:
                reason = payload[2:].decode("utf-8")
            except UnicodeDecodeError:
                raise self._fail() from None
        if self._state == "open":
            self._enqueue(encode_frame(Opcode.CLOSE, _close_payload(code)))
        self._state = "closed"
        self._buffer.clear()
        return Close(code, reason)

    def _send(self, opcode: Opcode, payload: bytes) -> None:
        if self._state != "open":
            raise ConnectionClosed(f"connection is {self._state}")
        frame = encode_frame(opcode, payload)
        if self._pending + len(frame) > self._limits.max_send_queue:
            raise SendQueueFull("send queue limit reached")
        self._enqueue(frame)

    def send_text(self, text: str) -> None:
        self._send(Opcode.TEXT, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        self._send(Opcode.BINARY, bytes(data))

    def close(self, code: int, reason: str = "") -> None:
        if self._state != "open":
            raise ConnectionClosed(f"connection is {self._state}")
        if not _sendable_code(code):
            raise ValueError(f"close code {code} cannot be sent")
        raw_reason = reason.encode("utf-8")
        if len(raw_reason) > _REASON_MAX:
            raise ValueError("close reason is longer than 123 bytes")
        self._enqueue(encode_frame(Opcode.CLOSE, _close_payload(code, raw_reason)))
        self._state = "closing"

    def data_to_send(self) -> bytes:
        data = b"".join(self._queue)
        self._queue = []
        self._pending = 0
        return data
