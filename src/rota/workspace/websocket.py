"""RFC 6455 WebSocket codec for the workspace server (technical design 4.15).

Sans-IO: no sockets, threads or clocks. The server feeds received bytes to
Connection.receive and writes what Connection.data_to_send returns. The
module enforces the frame, message, fragment and send queue limits and the
close handshake; Origin and device checks belong to auth.py.
"""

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


def accept_key(key: str) -> str:
    raise NotImplementedError


def check_handshake(method: str, headers: Mapping[str, str]) -> str:
    raise NotImplementedError


def handshake_response(key: str) -> bytes:
    raise NotImplementedError


def encode_frame(opcode: Opcode, payload: bytes, *, fin: bool = True) -> bytes:
    raise NotImplementedError


class Connection:
    def __init__(self, limits: Limits = DEFAULT_LIMITS) -> None:
        raise NotImplementedError

    @property
    def state(self) -> str:
        raise NotImplementedError

    @property
    def pending(self) -> int:
        raise NotImplementedError

    def receive(self, data: bytes) -> list[Event]:
        raise NotImplementedError

    def send_text(self, text: str) -> None:
        raise NotImplementedError

    def send_binary(self, data: bytes) -> None:
        raise NotImplementedError

    def close(self, code: int, reason: str = "") -> None:
        raise NotImplementedError

    def data_to_send(self) -> bytes:
        raise NotImplementedError
