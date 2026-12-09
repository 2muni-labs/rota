"""Workspace server skeleton (technical design 4.15, m-ws-server).

Binds only a Tailscale address, terminates TLS, answers one HTTP request per
connection (static files and the WebSocket upgrade), checks the device and the
Origin, and runs the first message of every WebSocket connection: hello and
the protocol major version. Later tasks plug in through Application; this
module never imports them.
"""

import asyncio
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from rota.workspace import auth, websocket

PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
WS_PATH = "/ws"
DEFAULT_PORT = 8443
MAX_REQUEST_HEAD = 16384
REQUEST_TIMEOUT = 10.0
HELLO_TIMEOUT = 10.0
CLOSE_TIMEOUT = 5.0
MAX_ERROR_MESSAGE = 512
CLOSE_POLICY = 1008
LIMITS = websocket.Limits(
    max_frame=131072,
    max_message=131072,
    max_fragments=64,
    max_send_queue=4194304,
)
CLIENT_TYPES = frozenset(
    {
        "snapshot_request",
        "layout_change",
        "term_open",
        "term_ack",
        "term_input",
        "term_resize",
        "term_take",
        "term_close",
    }
)
ERROR_CODES = (
    "bad_message",
    "message_too_large",
    "protocol_major_mismatch",
    "view_only",
    "input_locked",
    "instance_mismatch",
    "instance_ended",
    "not_owner",
    "owner_gen_stale",
    "seq_duplicate",
    "seq_out_of_order",
    "resize_out_of_range",
    "resyncing",
    "unsupported_terminal_state",
    "layout_conflict",
    "layout_invalid",
)
STATIC_ROOT = Path(__file__).parent / "client"
CONTENT_TYPES: Mapping[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


class ServerConfigError(Exception):
    """The server cannot start with this configuration."""


class HttpError(Exception):
    """An HTTP request is answered with this status and closed."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class BadMessage(Exception):
    """A client message the server cannot take: error code bad_message."""


class MajorMismatch(Exception):
    """hello names another protocol major version."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ServerConfig:
    address: str
    port: int
    host: str
    cert_file: Path
    key_file: Path
    allow_list: Path


@dataclass(frozen=True, slots=True)
class Request:
    method: str
    target: str
    headers: dict[str, str]


@dataclass(frozen=True, slots=True)
class Hello:
    major: int
    minor: int
    features: tuple[str, ...]
    events: tuple[int, int] | None
    """(stream_gen, last_seq) of the last state event, or None."""


@dataclass(frozen=True, slots=True)
class Welcome:
    """What the application adds to welcome, and the messages that follow it."""

    input_locked: bool
    events: dict[str, object]
    follow: tuple[dict[str, object], ...] = ()


class Client:
    """One WebSocket connection, as the application sees it."""

    def __init__(
        self,
        conn_gen: int,
        device: auth.Device,
        addr: str,
        connection: websocket.Connection,
        writer: asyncio.StreamWriter,
    ) -> None:
        self.conn_gen = conn_gen
        self.device = device
        self.addr = addr
        self._connection = connection
        self._writer = writer

    def send(self, message: Mapping[str, object]) -> None:
        raise NotImplementedError

    def send_binary(self, data: bytes) -> None:
        raise NotImplementedError

    def close(self, code: int, reason: str = "") -> None:
        raise NotImplementedError


class Application(Protocol):
    def on_hello(self, client: Client, hello: Hello) -> Welcome: ...

    def on_message(self, client: Client, message: dict[str, object]) -> None: ...

    def on_close(self, client: Client) -> None: ...


class SkeletonApplication:
    """Until m-ws-wire: an empty snapshot, and every later message refused."""

    def on_hello(self, client: Client, hello: Hello) -> Welcome:
        raise NotImplementedError

    def on_message(self, client: Client, message: dict[str, object]) -> None:
        raise NotImplementedError

    def on_close(self, client: Client) -> None:
        raise NotImplementedError


def check_bind_address(address: str) -> str:
    raise NotImplementedError


def check_host(host: str) -> str:
    raise NotImplementedError


def check_port(port: int) -> int:
    raise NotImplementedError


def expected_origin(host: str, port: int) -> str:
    raise NotImplementedError


def make_ssl_context(cert_file: Path, key_file: Path) -> ssl.SSLContext:
    raise NotImplementedError


def parse_hello(text: str) -> Hello:
    raise NotImplementedError


def parse_client_message(text: str) -> dict[str, object]:
    raise NotImplementedError


def error_message(
    code: str, message: str, *, server_protocol: bool = False
) -> dict[str, object]:
    raise NotImplementedError


def parse_request_head(data: bytes) -> Request:
    raise NotImplementedError


def static_path(root: Path, target: str) -> Path:
    raise NotImplementedError


def http_response(
    status: int,
    *,
    content_type: str | None = None,
    body: bytes = b"",
    head: bool = False,
    extra: Mapping[str, str] | None = None,
) -> bytes:
    raise NotImplementedError


class Server:
    def __init__(
        self,
        *,
        origin: str,
        whois: auth.StableIdSource,
        allow_list: auth.AllowListFile,
        app: Application,
        static_root: Path = STATIC_ROOT,
        request_timeout: float = REQUEST_TIMEOUT,
        hello_timeout: float = HELLO_TIMEOUT,
        close_timeout: float = CLOSE_TIMEOUT,
        recheck_seconds: float = auth.RECHECK_SECONDS,
    ) -> None:
        self.origin = origin
        self.whois = whois
        self.allow_list = allow_list
        self.app = app
        self.static_root = static_root
        self.request_timeout = request_timeout
        self.hello_timeout = hello_timeout
        self.close_timeout = close_timeout
        self.recheck_seconds = recheck_seconds

    @property
    def connections(self) -> Mapping[int, Client]:
        raise NotImplementedError

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        raise NotImplementedError

    async def recheck_once(self) -> None:
        raise NotImplementedError

    async def recheck_loop(self) -> None:
        raise NotImplementedError


async def serve(config: ServerConfig, *, app: Application | None = None) -> None:
    raise NotImplementedError
