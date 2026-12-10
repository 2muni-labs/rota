"""Workspace server skeleton (technical design 4.15, m-ws-server).

Binds only a Tailscale address, terminates TLS, answers one HTTP request per
connection (static files and the WebSocket upgrade), checks the device and the
Origin, and runs the first message of every WebSocket connection: hello and
the protocol major version. Later tasks plug in through Application; this
module never imports them.
"""

import asyncio
import http
import ipaddress
import itertools
import json
import re
import ssl
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from rota.workspace import auth, websocket

PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 1
WS_PATH = "/ws"
DEFAULT_PORT = 8443
MAX_REQUEST_HEAD = 16384
REQUEST_TIMEOUT = 10.0
HELLO_TIMEOUT = 10.0
CLOSE_TIMEOUT = 5.0
WRITE_TIMEOUT = 10.0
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
    "instance_unknown",
    "terminal_unavailable",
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
PLAIN_TEXT = "text/plain; charset=utf-8"

_HOST_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_FEATURE = re.compile(r"[a-z][a-z0-9_]{0,31}")
_METHOD = re.compile(r"[A-Z0-9!#$%&'*+.^_`|~-]+")
_REQUEST_LINE = re.compile(r"([^ ]+) (/[^\x00-\x20\x7f]*) HTTP/1\.1")
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
_HEADER_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_HELLO_KEYS = frozenset({"type", "protocol", "features", "events"})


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


class _EndedEarly(Exception):
    """The peer closed the connection before the request head was complete."""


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
        # Set by Server.handle: runs once the server has sent a close frame.
        self._on_closing: Callable[[], None] | None = None
        self._ended = False

    @property
    def ended(self) -> bool:
        """True once the server has finished with this connection."""
        return self._ended

    def end(self) -> None:
        """Mark the connection finished: later calls do nothing."""
        self._ended = True

    def flush(self) -> None:
        """Hand the bytes the connection has queued to the transport."""
        if self._ended:
            return
        data = self._connection.data_to_send()
        if data:
            self._writer.write(data)

    def _transport_full(self) -> bool:
        return self._writer.transport.get_write_buffer_size() > LIMITS.max_send_queue

    def send(self, message: Mapping[str, object]) -> None:
        if self._ended or self._connection.state != "open":
            return
        if self._transport_full():
            self.close(websocket.CLOSE_SEND_QUEUE)
            return
        text = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        try:
            self._connection.send_text(text)
        except websocket.SendQueueFull:
            self.close(websocket.CLOSE_SEND_QUEUE)
            return
        self.flush()

    def send_binary(self, data: bytes) -> None:
        if self._ended or self._connection.state != "open":
            return
        if self._transport_full():
            self.close(websocket.CLOSE_SEND_QUEUE)
            return
        try:
            self._connection.send_binary(data)
        except websocket.SendQueueFull:
            self.close(websocket.CLOSE_SEND_QUEUE)
            return
        self.flush()

    def close(self, code: int, reason: str = "") -> None:
        if self._ended or self._connection.state != "open":
            return
        self._connection.close(code, reason)
        self.flush()
        if self._on_closing is not None:
            self._on_closing()


class Application(Protocol):
    def on_hello(self, client: Client, hello: Hello) -> Welcome: ...

    def on_message(self, client: Client, message: dict[str, object]) -> None: ...

    def on_close(self, client: Client) -> None: ...


class SkeletonApplication:
    """Until m-ws-wire: an empty snapshot, and every later message refused."""

    def on_hello(self, client: Client, hello: Hello) -> Welcome:
        return Welcome(
            False,
            {"stream_gen": 1, "mode": "snapshot", "from_seq": 0},
            (
                {
                    "type": "snapshot",
                    "stream_gen": 1,
                    "seq": 0,
                    "canvases": {},
                    "input_locked": False,
                },
            ),
        )

    def on_message(self, client: Client, message: dict[str, object]) -> None:
        client.send(error_message("bad_message", "not supported yet"))

    def on_close(self, client: Client) -> None:
        return None


def check_bind_address(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise ServerConfigError("the bind address is not an IP address") from None
    if getattr(ip, "scope_id", None) is not None or not any(
        ip in network for network in auth.TAILSCALE_NETWORKS
    ):
        raise ServerConfigError("the bind address is not a Tailscale address")
    return str(ip)


def check_host(host: str) -> str:
    labels = host.split(".") if isinstance(host, str) else []
    if (
        len(labels) < 2
        or len(host) > 253
        or not host.isascii()
        or any(_HOST_LABEL.fullmatch(label) is None for label in labels)
    ):
        raise ServerConfigError("the host is not a lowercase MagicDNS name")
    return host


def check_port(port: int) -> int:
    if type(port) is not int or not 1 <= port <= 65535:
        raise ServerConfigError("the port must be an integer from 1 to 65535")
    return port


def expected_origin(host: str, port: int) -> str:
    return f"https://{host}:{port}"


def make_ssl_context(cert_file: Path, key_file: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    except OSError, ssl.SSLError, ValueError:
        raise ServerConfigError(
            f"cannot load the certificate {cert_file} and the key {key_file}"
        ) from None
    return context


def _is_int(value: object) -> bool:
    return type(value) is int


def _load_object(text: str) -> dict[str, object]:
    try:
        data = json.loads(text)
    except ValueError, RecursionError:
        raise BadMessage("the message is not JSON") from None
    if not isinstance(data, dict):
        raise BadMessage("the message is not a JSON object")
    return data


def parse_hello(text: str) -> Hello:
    data = _load_object(text)
    if data.get("type") != "hello":
        raise BadMessage("the first message is not hello")
    protocol = data.get("protocol")
    if not isinstance(protocol, dict) or not _is_int(protocol.get("major")):
        raise BadMessage("hello has no protocol major version")
    major = protocol["major"]
    if major != PROTOCOL_MAJOR:
        raise MajorMismatch("the protocol major version differs")
    if set(data) - _HELLO_KEYS or "features" not in data:
        raise BadMessage("hello has the wrong keys")
    if set(protocol) != {"major", "minor"}:
        raise BadMessage("hello protocol has the wrong keys")
    minor = protocol["minor"]
    if not _is_int(minor) or minor < 0:
        raise BadMessage("hello protocol minor is not a non-negative integer")
    features = data["features"]
    if (
        not isinstance(features, list)
        or len(features) > 32
        or len(set(map(str, features))) != len(features)
        or any(
            not isinstance(item, str) or _FEATURE.fullmatch(item) is None
            for item in features
        )
    ):
        raise BadMessage("hello features are invalid")
    events: tuple[int, int] | None = None
    if "events" in data:
        raw = data["events"]
        if (
            not isinstance(raw, dict)
            or set(raw) != {"stream_gen", "last_seq"}
            or not _is_int(raw["stream_gen"])
            or not _is_int(raw["last_seq"])
            or raw["stream_gen"] < 1
            or raw["last_seq"] < 0
        ):
            raise BadMessage("hello events are invalid")
        events = (raw["stream_gen"], raw["last_seq"])
    return Hello(major, minor, tuple(features), events)


def parse_client_message(text: str) -> dict[str, object]:
    data = _load_object(text)
    kind = data.get("type")
    if not isinstance(kind, str) or kind not in CLIENT_TYPES:
        raise BadMessage("the message type is not known")
    return data


def error_message(
    code: str, message: str, *, server_protocol: bool = False
) -> dict[str, object]:
    if code not in ERROR_CODES:
        raise ValueError(f"unknown error code: {code!r}")
    out: dict[str, object] = {
        "type": "error",
        "code": code,
        "message": message[:MAX_ERROR_MESSAGE],
    }
    if server_protocol:
        out["server_protocol"] = {"major": PROTOCOL_MAJOR, "minor": PROTOCOL_MINOR}
    return out


def parse_request_head(data: bytes) -> Request:
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise HttpError(400) from None
    if not text.endswith("\r\n\r\n"):
        raise HttpError(400)
    lines = text[:-4].split("\r\n")
    match = _REQUEST_LINE.fullmatch(lines[0])
    if match is None or _METHOD.fullmatch(match.group(1)) is None:
        raise HttpError(400)
    headers: dict[str, str] = {}
    seen: set[str] = set()
    for line in lines[1:]:
        if line[:1] in (" ", "\t"):
            raise HttpError(400)
        name, colon, value = line.partition(":")
        if not colon or _HEADER_NAME.fullmatch(name) is None:
            raise HttpError(400)
        if _HEADER_CONTROL.search(value) is not None:
            raise HttpError(400)
        lowered = name.lower()
        if lowered in seen:
            raise HttpError(400)
        seen.add(lowered)
        headers[name] = value.strip(" \t")
    for name, value in headers.items():
        lowered = name.lower()
        if lowered == "transfer-encoding" or (
            lowered == "content-length" and value != "0"
        ):
            raise HttpError(400)
    return Request(match.group(1), match.group(2), headers)


def static_path(root: Path, target: str) -> Path:
    path = target.split("?", 1)[0]
    if path == "/":
        path = "/index.html"
    if not path.startswith("/") or any(c in path for c in ("%", "\\", "\x00")):
        raise HttpError(404)
    segments = path[1:].split("/")
    if any(not s or s.startswith(".") for s in segments):
        raise HttpError(404)
    if Path(segments[-1]).suffix not in CONTENT_TYPES:
        raise HttpError(404)
    try:
        base = root.resolve()
        candidate = root
        for segment in segments:
            candidate = candidate / segment
            if candidate.is_symlink():
                raise HttpError(404)
        resolved = candidate.resolve()
        if not resolved.is_relative_to(base) or not resolved.is_file():
            raise HttpError(404)
    except OSError, ValueError:
        raise HttpError(404) from None
    return resolved


def http_response(
    status: int,
    *,
    content_type: str | None = None,
    body: bytes = b"",
    head: bool = False,
    extra: Mapping[str, str] | None = None,
) -> bytes:
    lines = [f"HTTP/1.1 {status} {http.HTTPStatus(status).phrase}"]
    lines.append(f"Content-Length: {len(body)}")
    if content_type is not None:
        lines.append(f"Content-Type: {content_type}")
    lines.append("X-Content-Type-Options: nosniff")
    lines.append("Cache-Control: no-cache")
    lines.append("Connection: close")
    for name, value in (extra or {}).items():
        lines.append(f"{name}: {value}")
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    return raw if head else raw + body


async def send_response(
    writer: asyncio.StreamWriter, data: bytes, *, timeout: float
) -> bool:
    """Write an HTTP response; abort the connection if it is not read in time."""
    writer.write(data)
    try:
        async with asyncio.timeout(timeout):
            await writer.drain()
    except TimeoutError:
        writer.transport.abort()
        return False
    return True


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
        write_timeout: float = WRITE_TIMEOUT,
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
        self.write_timeout = write_timeout
        self.recheck_seconds = recheck_seconds
        self._clients: dict[int, Client] = {}
        self._generation = itertools.count(1)

    @property
    def connections(self) -> Mapping[int, Client]:
        return MappingProxyType(self._clients)

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await self._handle(reader, writer)
        except OSError:
            pass  # the peer went away, or TLS failed: nothing to answer
        finally:
            writer.close()
            try:
                async with asyncio.timeout(self.close_timeout):
                    await writer.wait_closed()
            except TimeoutError:
                writer.transport.abort()
            except OSError:
                pass

    async def _respond(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        *,
        head: bool = False,
        extra: Mapping[str, str] | None = None,
    ) -> None:
        """Answer with a short fixed plain-text body; nothing of the request."""
        body = (http.HTTPStatus(status).phrase + "\n").encode("ascii")
        await send_response(
            writer,
            http_response(
                status, content_type=PLAIN_TEXT, body=body, head=head, extra=extra
            ),
            timeout=self.write_timeout,
        )

    async def _read_head(self, reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
        """The request head through the blank line, and the bytes after it."""
        buffer = bytearray()
        try:
            async with asyncio.timeout(self.request_timeout):
                while True:
                    end = buffer.find(b"\r\n\r\n")
                    if end >= 0:
                        return bytes(buffer[: end + 4]), bytes(buffer[end + 4 :])
                    if len(buffer) >= MAX_REQUEST_HEAD:
                        raise HttpError(431)
                    chunk = await reader.read(MAX_REQUEST_HEAD - len(buffer))
                    if not chunk:
                        raise _EndedEarly
                    buffer += chunk
        except TimeoutError:
            raise HttpError(408) from None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw, rest = await self._read_head(reader)
            request = parse_request_head(raw)
        except _EndedEarly:
            return
        except HttpError as exc:
            await self._respond(writer, exc.status)
            return
        head = request.method == "HEAD"
        # Nothing of the request is looked at before the device is known.
        peer = writer.get_extra_info("peername")
        addr = peer[0] if isinstance(peer, tuple) and peer else None
        try:
            if not isinstance(addr, str):
                raise auth.AuthError("no peer address")
            device = await asyncio.to_thread(
                auth.authorize, self.whois, self.allow_list.current(), addr
            )
        except auth.AuthError:
            await self._respond(writer, 403, head=head)
            return
        if request.method not in ("GET", "HEAD"):
            await self._respond(writer, 405, extra={"Allow": "GET, HEAD"})
            return
        path = request.target.split("?", 1)[0]
        try:
            auth.check_origin(request.headers, self.origin, required=path == WS_PATH)
        except auth.AuthError:
            await self._respond(writer, 403, head=head)
            return
        if path == WS_PATH:
            try:
                key = websocket.check_handshake(request.method, request.headers)
            except websocket.HandshakeError as exc:
                await self._respond(writer, exc.status, head=head)
                return
            await self._websocket(reader, writer, device, addr, key, rest)
            return
        try:
            file = static_path(self.static_root, request.target)
            body = await asyncio.to_thread(file.read_bytes)
        except HttpError as exc:
            await self._respond(writer, exc.status, head=head)
            return
        except OSError:
            await self._respond(writer, 404, head=head)
            return
        await send_response(
            writer,
            http_response(
                200,
                content_type=CONTENT_TYPES[file.suffix],
                body=body,
                head=head,
            ),
            timeout=self.write_timeout,
        )

    async def _websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        device: auth.Device,
        addr: str,
        key: str,
        pending: bytes,
    ) -> None:
        loop = asyncio.get_running_loop()
        conn_gen = next(self._generation)
        connection = websocket.Connection(LIMITS)
        client = Client(conn_gen, device, addr, connection, writer)
        timers: list[asyncio.TimerHandle] = []

        def hang_up() -> None:
            writer.transport.abort()

        def closing() -> None:
            # The close frame is out: wait for the answer, but not for ever.
            timers.append(loop.call_later(self.close_timeout, hang_up))

        client._on_closing = closing
        self._clients[conn_gen] = client
        said_hello = False
        try:
            writer.write(websocket.handshake_response(key))
            hello_timer = loop.call_later(
                self.hello_timeout, client.close, CLOSE_POLICY, "no hello"
            )
            timers.append(hello_timer)
            data = pending
            while True:
                if data:
                    was_open = connection.state == "open"
                    try:
                        events = connection.receive(data)
                    except websocket.ProtocolError:
                        client.flush()
                        return
                    client.flush()
                    for event in events:
                        if not was_open or not isinstance(event, websocket.Message):
                            continue
                        if said_hello:
                            self._on_message(client, event)
                        elif self._on_first_message(client, event):
                            said_hello = True
                            hello_timer.cancel()
                        if connection.state != "open":
                            was_open = False
                if connection.state == "closed":
                    return
                data = await reader.read(65536)
                if not data:
                    return
        finally:
            for timer in timers:
                timer.cancel()
            client.end()
            del self._clients[conn_gen]
            if said_hello:
                self.app.on_close(client)

    def _on_first_message(self, client: Client, message: websocket.Message) -> bool:
        """Take hello; True once the application has welcomed the client."""
        if not isinstance(message.data, str):
            client.send(error_message("bad_message", "hello must be a text message"))
            client.close(CLOSE_POLICY, "bad hello")
            return False
        try:
            hello = parse_hello(message.data)
        except MajorMismatch:
            client.send(
                error_message(
                    "protocol_major_mismatch",
                    "this server speaks another protocol major version",
                    server_protocol=True,
                )
            )
            client.close(websocket.CLOSE_MAJOR_MISMATCH, "protocol major mismatch")
            return False
        except BadMessage as exc:
            client.send(error_message("bad_message", str(exc)))
            client.close(CLOSE_POLICY, "bad hello")
            return False
        welcome = self.app.on_hello(client, hello)
        client.send(
            {
                "type": "welcome",
                "protocol": {"major": PROTOCOL_MAJOR, "minor": PROTOCOL_MINOR},
                "conn_gen": client.conn_gen,
                "device": {
                    "name": client.device.name,
                    "permission": client.device.access,
                },
                "input_locked": welcome.input_locked,
                "events": welcome.events,
            }
        )
        for follow in welcome.follow:
            client.send(follow)
        return True

    def _on_message(self, client: Client, message: websocket.Message) -> None:
        if not isinstance(message.data, str):
            client.send(error_message("bad_message", "binary messages are not taken"))
            return
        try:
            parsed = parse_client_message(message.data)
        except BadMessage as exc:
            client.send(error_message("bad_message", str(exc)))
            return
        self.app.on_message(client, parsed)

    async def recheck_once(self) -> None:
        allow = self.allow_list.current()
        stable = {gen: c.device.stable_id for gen, c in self._clients.items()}
        revoked = set(auth.recheck(stable, allow))
        for conn_gen, client in self._clients.items():
            if conn_gen in revoked:
                continue
            device = allow.find(client.device.stable_id)
            if device is not None and device.access != client.device.access:
                revoked.add(conn_gen)
        for conn_gen in sorted(revoked):
            client = self._clients.get(conn_gen)
            if client is not None:
                client.close(websocket.CLOSE_REVOKED, "access revoked")

    async def recheck_loop(self) -> None:
        while True:
            await asyncio.sleep(self.recheck_seconds)
            await self.recheck_once()


async def serve(
    config: ServerConfig,
    *,
    app: Application | None = None,
    background: Sequence[Callable[[], Awaitable[None]]] = (),
) -> None:
    address = check_bind_address(config.address)
    host = check_host(config.host)
    port = check_port(config.port)
    context = make_ssl_context(config.cert_file, config.key_file)
    whois = auth.WhoisClient(auth.read_credentials())
    server = Server(
        origin=expected_origin(host, port),
        whois=whois,
        allow_list=auth.AllowListFile(config.allow_list),
        app=app if app is not None else SkeletonApplication(),
    )
    listener = await asyncio.start_server(
        server.handle,
        host=address,
        port=port,
        ssl=context,
        ssl_handshake_timeout=REQUEST_TIMEOUT,
    )
    async with listener:
        async with asyncio.TaskGroup() as group:
            group.create_task(server.recheck_loop())
            group.create_task(listener.serve_forever())
            for start in background:
                group.create_task(_await(start()))


async def _await(awaitable: Awaitable[None]) -> None:
    await awaitable
