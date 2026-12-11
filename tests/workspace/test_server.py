"""The workspace server skeleton (m-ws-server, technical design 4.15).

Server.handle runs on one end of a socket pair without TLS (the gate sandbox
denies binding a port), with a fake whois and a temporary allow list; serve()
itself, which binds a Tailscale address with
TLS, is checked with asyncio.start_server replaced. Client frames are built
with the independent helpers of test_websocket, and every JSON message the
server sends is validated against schemas/workspace/protocol.v1.json.
"""

import ast
import asyncio
import json
import socket
import ssl
import struct
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path

import jsonschema
import pytest

from rota.workspace import auth, server
from rota.workspace import websocket as ws
from rota.workspace.server import (
    BadMessage,
    Client,
    Hello,
    HttpError,
    MajorMismatch,
    Request,
    ServerConfig,
    ServerConfigError,
    SkeletonApplication,
    Welcome,
)
from test_websocket import KEY, client_frame, close_payload, server_frames

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "schemas" / "workspace"
SCHEMA = json.loads((CONTRACT / "protocol.v1.json").read_text(encoding="utf-8"))
EXAMPLES = CONTRACT / "examples"
SERVER_SOURCE = ROOT / "src" / "rota" / "workspace" / "server.py"

HOST = "mac.tail1234.ts.net"
ORIGIN = f"https://{HOST}:8443"
NODE = "nodeA1CNTRL"
OTHER = "nodeB2CNTRL"
TIMEOUT = 5.0
PEER = "100.64.0.9"


def validator(definition: str) -> jsonschema.Draft202012Validator:
    s = dict(SCHEMA)
    s.pop("oneOf")
    s["$ref"] = f"#/$defs/{definition}"
    return jsonschema.Draft202012Validator(s)


SERVER_MESSAGES = validator("server")
CLIENT_HELLO = validator("client.hello")
SERVER_ERROR = validator("server.error")


# --- configuration checks ----------------------------------------------------


@pytest.mark.parametrize(
    ("given", "normal"),
    [
        ("100.64.0.1", "100.64.0.1"),
        ("100.127.255.254", "100.127.255.254"),
        ("fd7a:115c:a1e0::1", "fd7a:115c:a1e0::1"),
        ("FD7A:115C:A1E0:0:0:0:0:1", "fd7a:115c:a1e0::1"),
    ],
)
def test_check_bind_address_accepts_tailscale_addresses(
    given: str, normal: str
) -> None:
    assert server.check_bind_address(given) == normal


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "::",
        "127.0.0.1",
        "::1",
        "192.168.1.10",
        "10.0.0.1",
        "172.16.0.1",
        "100.63.255.255",
        "100.128.0.0",
        "fd7a:115c:a1e1::1",
        "fd7a:115c:a1e0::1%en0",
        "::ffff:100.64.0.1",
        "100.64.0.0/10",
        "localhost",
        HOST,
        " 100.64.0.1",
        "100.64.0.1 ",
        "",
    ],
)
def test_check_bind_address_refuses_everything_else(address: str) -> None:
    with pytest.raises(ServerConfigError):
        server.check_bind_address(address)


@pytest.mark.parametrize(
    "host",
    [
        HOST,
        "a.b",
        "my-mac.example-net.ts.net",
        "x" * 63 + ".ts.net",
        ".".join(["a" * 63] * 3 + ["b" * 61]),
    ],
)
def test_check_host_accepts_lowercase_dns_names(host: str) -> None:
    assert server.check_host(host) == host


@pytest.mark.parametrize(
    "host",
    [
        "",
        "mac",
        "Mac.tail1234.ts.net",
        "mac.tail1234.ts.net.",
        "mac..ts.net",
        ".mac.ts.net",
        "-mac.ts.net",
        "mac-.ts.net",
        "my_mac.ts.net",
        "mac.ts.net:8443",
        "mac ts.net",
        "x" * 64 + ".ts.net",
        ".".join(["a" * 63] * 3 + ["b" * 62]),
        "mäc.ts.net",
        "https://mac.ts.net",
        "mac.ts.net\n",
    ],
)
def test_check_host_refuses_other_names(host: str) -> None:
    with pytest.raises(ServerConfigError):
        server.check_host(host)


@pytest.mark.parametrize("port", [1, 443, 8443, 65535])
def test_check_port_accepts_the_range(port: int) -> None:
    assert server.check_port(port) == port


@pytest.mark.parametrize("port", [0, -1, 65536, True, False, "8443", 8443.0, None])
def test_check_port_refuses_the_rest(port: object) -> None:
    with pytest.raises(ServerConfigError):
        server.check_port(port)  # type: ignore[arg-type]


def test_expected_origin_always_names_the_port() -> None:
    assert server.expected_origin(HOST, 8443) == ORIGIN
    assert server.expected_origin(HOST, 443) == f"https://{HOST}:443"


def test_make_ssl_context_is_a_tls_server_with_tls_1_2_or_later(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, object]] = []

    def load_cert_chain(self: ssl.SSLContext, **kwargs: object) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", load_cert_chain)
    ctx = server.make_ssl_context(tmp_path / "c.pem", tmp_path / "k.pem")
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.protocol == ssl.PROTOCOL_TLS_SERVER
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert calls == [
        {"certfile": str(tmp_path / "c.pem"), "keyfile": str(tmp_path / "k.pem")}
    ]


def assert_no_chain(error: BaseException) -> None:
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__


def test_make_ssl_context_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ServerConfigError) as caught:
        server.make_ssl_context(tmp_path / "none.pem", tmp_path / "none.key")
    assert_no_chain(caught.value)


def test_make_ssl_context_never_shows_the_key_file(tmp_path: Path) -> None:
    cert = tmp_path / "c.pem"
    key = tmp_path / "k.pem"
    cert.write_text("not a certificate KEYMATERIAL-1\n", encoding="utf-8")
    key.write_text(
        "-----BEGIN PRIVATE KEY-----\nKEYMATERIAL-2\n-----END PRIVATE KEY-----\n",
        encoding="utf-8",
    )
    with pytest.raises(ServerConfigError) as caught:
        server.make_ssl_context(cert, key)
    assert_no_chain(caught.value)
    shown = "".join(traceback.format_exception(caught.value)) + repr(caught.value)
    assert "KEYMATERIAL" not in shown


# --- messages ----------------------------------------------------------------


def test_error_codes_are_the_schema_codes() -> None:
    assert server.ERROR_CODES == tuple(SCHEMA["$defs"]["code"]["enum"])


def test_client_types_are_the_schema_client_messages_but_hello() -> None:
    names = {
        name.removeprefix("client.")
        for name in SCHEMA["$defs"]
        if name.startswith("client.")
    }
    assert server.CLIENT_TYPES == names - {"hello"}


def hello(**fields: object) -> str:
    message: dict[str, object] = {
        "type": "hello",
        "protocol": {"major": 1, "minor": 0},
        "features": [],
    }
    for key, value in fields.items():
        if value is None:
            message.pop(key)
        else:
            message[key] = value
    return json.dumps(message)


def test_parse_hello_reads_the_examples() -> None:
    first = server.parse_hello((EXAMPLES / "client.hello.first.json").read_text())
    assert first == Hello(major=1, minor=0, features=(), events=None)
    resume = server.parse_hello((EXAMPLES / "client.hello.resume.json").read_text())
    assert resume == Hello(major=1, minor=0, features=(), events=(2, 118))


def test_parse_hello_keeps_minor_and_features_in_order() -> None:
    parsed = server.parse_hello(
        hello(protocol={"major": 1, "minor": 7}, features=["zoom", "a_b9"])
    )
    assert parsed == Hello(major=1, minor=7, features=("zoom", "a_b9"), events=None)
    assert isinstance(parsed.features, tuple)


@pytest.mark.parametrize(
    "text",
    [
        hello(protocol={"major": 2, "minor": 0}),
        hello(protocol={"major": 0, "minor": 0}),
        hello(protocol={"major": 2, "minor": 0}, features=None, extra=True),
        hello(protocol={"major": 2, "minor": "x", "patch": 1}),
        hello(protocol={"major": 99}),
    ],
)
def test_parse_hello_reports_another_major_before_the_rest(text: str) -> None:
    with pytest.raises(MajorMismatch):
        server.parse_hello(text)


BAD_HELLOS = [
    "not json",
    "[]",
    '"hello"',
    "null",
    hello(type="welcome"),
    hello(type=None),
    hello(protocol=None),
    hello(protocol=[1, 0]),
    hello(protocol={"minor": 0}),
    hello(protocol={"major": True, "minor": 0}),
    hello(protocol={"major": "1", "minor": 0}),
    hello(protocol={"major": 1.0, "minor": 0}),
    hello(protocol={"major": 1}),
    hello(protocol={"major": 1, "minor": -1}),
    hello(protocol={"major": 1, "minor": False}),
    hello(protocol={"major": 1, "minor": 0.5}),
    hello(protocol={"major": 1, "minor": 0, "patch": 0}),
    hello(features=None),
    hello(features="zoom"),
    hello(features=["zoom", "zoom"]),
    hello(features=["Zoom"]),
    hello(features=["1a"]),
    hello(features=["_a"]),
    hello(features=["a" * 33]),
    hello(features=["a-b"]),
    hello(features=[5]),
    hello(features=[f"f{i}" for i in range(33)]),
    hello(events={"stream_gen": 1}),
    hello(events={"last_seq": 0}),
    hello(events={"stream_gen": 0, "last_seq": 0}),
    hello(events={"stream_gen": 1, "last_seq": -1}),
    hello(events={"stream_gen": True, "last_seq": 0}),
    hello(events={"stream_gen": 1, "last_seq": True}),
    hello(events={"stream_gen": 1, "last_seq": 0, "x": 1}),
    hello(events=[1, 0]),
    hello(extra=1),
]


@pytest.mark.parametrize("text", BAD_HELLOS)
def test_parse_hello_refuses_a_bad_hello(text: str) -> None:
    with pytest.raises(BadMessage):
        server.parse_hello(text)


GOOD_HELLOS = [
    hello(),
    hello(features=[f"f{i}" for i in range(32)]),
    hello(features=["a" * 32]),
    hello(events={"stream_gen": 1, "last_seq": 0}),
    hello(protocol={"major": 1, "minor": 12}),
]


# jsonschema counts 1.0 as an integer; the parser takes only int (not bool).
INTEGRAL_FLOATS = [hello(protocol={"major": 1.0, "minor": 0})]


@pytest.mark.parametrize(
    "text", GOOD_HELLOS + [t for t in BAD_HELLOS[4:] if t not in INTEGRAL_FLOATS]
)
def test_parse_hello_agrees_with_the_schema(text: str) -> None:
    """For major 1 the parser takes exactly what the schema takes."""
    valid = CLIENT_HELLO.is_valid(json.loads(text))
    try:
        server.parse_hello(text)
    except BadMessage:
        accepted = False
    else:
        accepted = True
    assert accepted == valid, text


@pytest.mark.parametrize(
    "path",
    sorted(
        p
        for p in EXAMPLES.glob("client.*.json")
        if not p.name.startswith("client.hello")
    ),
    ids=lambda p: p.stem,
)
def test_parse_client_message_returns_each_example(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert server.parse_client_message(text) == json.loads(text)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        '"term_ack"',
        "5",
        "{}",
        '{"type": 5}',
        '{"type": null}',
        '{"type": "hello", "protocol": {"major": 1, "minor": 0}, "features": []}',
        '{"type": "welcome"}',
        '{"type": "TERM_ACK"}',
        '{"type": "unknown_type"}',
    ],
)
def test_parse_client_message_refuses_the_rest(text: str) -> None:
    with pytest.raises(BadMessage):
        server.parse_client_message(text)


def test_error_message_has_the_schema_shape() -> None:
    message = server.error_message("bad_message", "unknown type")
    assert message == {
        "type": "error",
        "code": "bad_message",
        "message": "unknown type",
    }
    SERVER_ERROR.validate(message)


def test_error_message_with_the_server_protocol() -> None:
    message = server.error_message(
        "protocol_major_mismatch", "update", server_protocol=True
    )
    assert message == {
        "type": "error",
        "code": "protocol_major_mismatch",
        "message": "update",
        "server_protocol": {"major": 1, "minor": 1},
    }
    SERVER_ERROR.validate(message)


def test_error_message_cuts_the_text_at_512_characters() -> None:
    message = server.error_message("bad_message", "가" * 600)
    assert message["message"] == "가" * 512
    SERVER_ERROR.validate(message)


@pytest.mark.parametrize("code", ["nope", "", "BAD_MESSAGE"])
def test_error_message_refuses_an_unknown_code(code: str) -> None:
    with pytest.raises(ValueError):
        server.error_message(code, "x")


# --- HTTP pieces -------------------------------------------------------------


def head(*lines: str, request: str = "GET / HTTP/1.1") -> bytes:
    return ("\r\n".join([request, *lines]) + "\r\n\r\n").encode("latin-1")


def test_parse_request_head_reads_method_target_and_headers() -> None:
    parsed = server.parse_request_head(
        head(
            "Host: h:1",
            "Origin:\t https://x:1 \t",
            "X-Empty:",
            request="GET /a?b HTTP/1.1",
        )
    )
    assert parsed == Request(
        method="GET",
        target="/a?b",
        headers={"Host": "h:1", "Origin": "https://x:1", "X-Empty": ""},
    )


def test_parse_request_head_keeps_a_tab_inside_a_value() -> None:
    parsed = server.parse_request_head(head("X: a\tb"))
    assert parsed.headers == {"X": "a\tb"}


def test_parse_request_head_without_headers() -> None:
    assert server.parse_request_head(head()) == Request("GET", "/", {})


def test_parse_request_head_accepts_a_zero_content_length() -> None:
    parsed = server.parse_request_head(head("Content-Length: 0"))
    assert parsed.headers == {"Content-Length": "0"}


@pytest.mark.parametrize(
    "data",
    [
        head(request="GET / HTTP/1.0"),
        head(request="GET / HTTP/2"),
        head(request="get / HTTP/1.1"),
        head(request="GET  / HTTP/1.1"),
        head(request="GET / HTTP/1.1 "),
        head(request="GET /a b HTTP/1.1"),
        head(request="GET http://x/ HTTP/1.1"),
        head(request="GET * HTTP/1.1"),
        head(request="GET"),
        head(request=""),
        head("Host h"),
        head(": v"),
        head("Bad Name: v"),
        head("Bad(Name): v"),
        head("Host: h", " folded"),
        head("Host: h", "\tfolded"),
        head("Origin: a", "origin: b"),
        head("Host: a", "Host: a"),
        head("Content-Length: 5"),
        head("Content-Length: x"),
        head("Transfer-Encoding: chunked"),
        head("transfer-encoding: identity"),
        head("X: café"),
        head(request="GET /café HTTP/1.1"),
        head("X: a\x00b"),
        head("X: a\x7fb"),
        head("X: a\x1bb"),
        head(request="GET /\x01 HTTP/1.1"),
    ],
)
def test_parse_request_head_refuses_a_bad_head_with_400(data: bytes) -> None:
    with pytest.raises(HttpError) as caught:
        server.parse_request_head(data)
    assert caught.value.status == 400


@pytest.fixture
def static(tmp_path: Path) -> Path:
    root = tmp_path / "client"
    (root / "sub").mkdir(parents=True)
    (root / "index.html").write_text("<h1>ok</h1>\n", encoding="utf-8")
    (root / "app.js").write_text("export {};\n", encoding="utf-8")
    (root / "sub" / "x.css").write_text("a{}\n", encoding="utf-8")
    (root / ".hidden.js").write_text("secret\n", encoding="utf-8")
    (root / "notes.txt").write_text("text\n", encoding="utf-8")
    (root / "dir.js").mkdir()
    outside = tmp_path / "outside.js"
    outside.write_text("outside\n", encoding="utf-8")
    (root / "link.js").symlink_to(outside)
    (root / "inner.js").symlink_to(root / "app.js")
    (tmp_path / "outdir").mkdir()
    (tmp_path / "outdir" / "y.js").write_text("y\n", encoding="utf-8")
    (root / "linkdir").symlink_to(tmp_path / "outdir")
    return root


@pytest.mark.parametrize(
    ("target", "relative"),
    [
        ("/", "index.html"),
        ("/?v=1", "index.html"),
        ("/index.html", "index.html"),
        ("/app.js", "app.js"),
        ("/app.js?v=2&x=/../y", "app.js"),
        ("/sub/x.css", "sub/x.css"),
    ],
)
def test_static_path_finds_files_under_the_root(
    static: Path, target: str, relative: str
) -> None:
    assert server.static_path(static, target) == (static / relative).resolve()


@pytest.mark.parametrize(
    "target",
    [
        "/missing.js",
        "/../outside.js",
        "/sub/../app.js",
        "/./app.js",
        "//app.js",
        "/sub//x.css",
        "/%2e%2e/outside.js",
        "/app%2ejs",
        "/sub\\x.css",
        "/app.js\x00",
        "/.hidden.js",
        "/notes.txt",
        "/sub",
        "/sub/",
        "/dir.js",
        "/link.js",
        "/inner.js",
        "/linkdir/y.js",
        "/INDEX.HTML",
    ],
)
def test_static_path_refuses_with_404(static: Path, target: str) -> None:
    with pytest.raises(HttpError) as caught:
        server.static_path(static, target)
    assert caught.value.status == 404


def test_http_response_has_exactly_these_lines() -> None:
    assert server.http_response(
        200, content_type="text/html; charset=utf-8", body=b"<p>"
    ) == (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Length: 3\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"X-Content-Type-Options: nosniff\r\n"
        b"Cache-Control: no-cache\r\n"
        b"Connection: close\r\n"
        b"\r\n"
        b"<p>"
    )


def test_http_response_for_head_keeps_the_length_and_drops_the_body() -> None:
    assert server.http_response(200, content_type="a/b", body=b"12345", head=True) == (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Length: 5\r\n"
        b"Content-Type: a/b\r\n"
        b"X-Content-Type-Options: nosniff\r\n"
        b"Cache-Control: no-cache\r\n"
        b"Connection: close\r\n"
        b"\r\n"
    )


def test_http_response_with_extra_headers_and_no_type() -> None:
    assert server.http_response(405, extra={"Allow": "GET, HEAD"}) == (
        b"HTTP/1.1 405 Method Not Allowed\r\n"
        b"Content-Length: 0\r\n"
        b"X-Content-Type-Options: nosniff\r\n"
        b"Cache-Control: no-cache\r\n"
        b"Connection: close\r\n"
        b"Allow: GET, HEAD\r\n"
        b"\r\n"
    )


# --- Client ------------------------------------------------------------------


class FakeTransport:
    def __init__(self) -> None:
        self.buffered = 0

    def get_write_buffer_size(self) -> int:
        return self.buffered


class FakeWriter:
    def __init__(self) -> None:
        self.data = bytearray()
        self.transport = FakeTransport()

    def write(self, data: bytes) -> None:
        self.data += data

    def frames(self) -> list[tuple[bool, int, bytes]]:
        out = server_frames(bytes(self.data))
        self.data.clear()
        return out


DEVICE = auth.Device(NODE, "ipad", "input")


def make_client(writer: FakeWriter | None = None) -> tuple[Client, FakeWriter]:
    writer = writer or FakeWriter()
    client = Client(7, DEVICE, "100.64.0.9", ws.Connection(server.LIMITS), writer)  # type: ignore[arg-type]
    return client, writer


def test_client_send_writes_one_compact_utf8_text_frame() -> None:
    client, writer = make_client()
    client.send({"type": "error", "code": "bad_message", "message": "한글 ok"})
    assert writer.frames() == [
        (
            True,
            ws.Opcode.TEXT,
            '{"type":"error","code":"bad_message","message":"한글 ok"}'.encode(),
        )
    ]


def test_client_send_binary_writes_one_binary_frame() -> None:
    client, writer = make_client()
    client.send_binary(b"\x00\x01out")
    assert writer.frames() == [(True, ws.Opcode.BINARY, b"\x00\x01out")]


def test_client_close_writes_one_close_frame_once() -> None:
    client, writer = make_client()
    client.close(4000, "revoked")
    client.close(4000)
    frames = writer.frames()
    assert frames == [(True, ws.Opcode.CLOSE, close_payload(4000, b"revoked"))]


def test_client_send_after_close_writes_nothing() -> None:
    client, writer = make_client()
    client.close(1000)
    writer.frames()
    client.send({"type": "error", "code": "bad_message", "message": "x"})
    client.send_binary(b"x")
    assert writer.data == b""


def test_a_full_transport_buffer_closes_with_4002_instead_of_sending() -> None:
    client, writer = make_client()
    writer.transport.buffered = server.LIMITS.max_send_queue + 1
    client.send({"type": "error", "code": "bad_message", "message": "x"})
    assert writer.frames() == [(True, ws.Opcode.CLOSE, close_payload(4002))]
    client.send_binary(b"more")
    assert writer.data == b""


def test_a_full_send_queue_closes_with_4002() -> None:
    writer = FakeWriter()
    small = ws.Limits(max_send_queue=8)
    client = Client(1, DEVICE, "100.64.0.9", ws.Connection(small), writer)  # type: ignore[arg-type]
    client.send_binary(b"x" * 64)
    assert writer.frames() == [(True, ws.Opcode.CLOSE, close_payload(4002))]


def test_a_buffer_at_the_limit_still_sends() -> None:
    client, writer = make_client()
    writer.transport.buffered = server.LIMITS.max_send_queue
    client.send_binary(b"x")
    assert writer.frames() == [(True, ws.Opcode.BINARY, b"x")]


# --- the running server ------------------------------------------------------


class FakeWhois:
    def __init__(self, ids: dict[str, str]) -> None:
        self.ids = ids
        self.calls: list[str] = []

    def stable_id(self, addr: str) -> str:
        self.calls.append(addr)
        if addr not in self.ids:
            raise auth.WhoisError("unknown address")
        return self.ids[addr]


@dataclass
class RecordingApp:
    welcome: Welcome = field(
        default_factory=lambda: Welcome(
            input_locked=True,
            events={"stream_gen": 3, "mode": "replay", "from_seq": 7},
            follow=(
                {
                    "type": "event",
                    "stream_gen": 3,
                    "seq": 8,
                    "kind": "input_lock",
                    "input_locked": True,
                },
                {
                    "type": "event",
                    "stream_gen": 3,
                    "seq": 9,
                    "kind": "input_lock",
                    "input_locked": False,
                },
            ),
        )
    )
    hellos: list[tuple[int, Hello]] = field(default_factory=list)
    messages: list[tuple[int, dict[str, object]]] = field(default_factory=list)
    closed: list[int] = field(default_factory=list)
    reply: bool = False

    def on_hello(self, client: Client, hello: Hello) -> Welcome:
        self.hellos.append((client.conn_gen, hello))
        return self.welcome

    def on_message(self, client: Client, message: dict[str, object]) -> None:
        self.messages.append((client.conn_gen, message))
        if self.reply:
            client.send(server.error_message("view_only", "echo"))

    def on_close(self, client: Client) -> None:
        self.closed.append(client.conn_gen)


def write_allow(path: Path, *devices: tuple[str, str, str]) -> None:
    body = {
        "version": 1,
        "devices": [
            {"stable_id": sid, "name": name, "access": access}
            for sid, name, access in devices
        ],
    }
    path.write_text(json.dumps(body), encoding="utf-8")


class PeerWriter(asyncio.StreamWriter):
    def get_extra_info(self, name: str, default: object = None) -> object:
        if name == "peername":
            return (PEER, 50123)
        return super().get_extra_info(name, default)


@dataclass
class Harness:
    server: server.Server
    whois: FakeWhois
    allow: Path
    app: object
    tasks: list[asyncio.Task[None]] = field(default_factory=list)

    async def open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect a client to Server.handle through a socket pair.

        The gate sandbox denies binding a port, even on loopback, so the tests
        hand one end of a socket pair to handle() as start_server would, with
        PEER as the remote address.
        """
        loop = asyncio.get_running_loop()
        near, far = socket.socketpair()
        reader = asyncio.StreamReader(limit=1 << 20)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await loop.connect_accepted_socket(lambda: protocol, sock=far)
        writer = PeerWriter(transport, protocol, reader, loop)
        self.tasks.append(asyncio.create_task(self.server.handle(reader, writer)))
        return await asyncio.open_connection(sock=near, limit=1 << 20)

    async def http(self, raw: bytes) -> tuple[int, dict[str, str], bytes]:
        reader, writer = await self.open()
        writer.write(raw)
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), TIMEOUT)
        writer.close()
        return parse_response(data)

    async def ws(
        self, *, path: str = "/ws", origin: str | None = ORIGIN, **headers: str
    ) -> WsClient:
        reader, writer = await self.open()
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {HOST}:8443",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {KEY}",
            "Sec-WebSocket-Version: 13",
        ]
        if origin is not None:
            lines.append(f"Origin: {origin}")
        lines += [f"{k.replace('_', '-')}: {v}" for k, v in headers.items()]
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        await writer.drain()
        response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), TIMEOUT)
        assert response.startswith(b"HTTP/1.1 101 "), response
        _, answer, _ = parse_response(response)
        assert answer["sec-websocket-accept"] == ws.accept_key(KEY)
        return WsClient(reader, writer)


def parse_response(data: bytes) -> tuple[int, dict[str, str], bytes]:
    head_part, _, body = data.partition(b"\r\n\r\n")
    lines = head_part.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(": ")
        headers[name.lower()] = value
    return status, headers, body


class WsClient:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer

    async def send(self, frame: bytes) -> None:
        self.writer.write(frame)
        await self.writer.drain()

    async def send_text(self, text: str) -> None:
        await self.send(client_frame(ws.Opcode.TEXT, text.encode()))

    async def send_json(self, message: object) -> None:
        await self.send_text(json.dumps(message))

    async def hello(self) -> dict[str, object]:
        await self.send_text(hello())
        return await self.recv_json()

    async def recv(self) -> tuple[int, bytes]:
        async def frame() -> tuple[int, bytes]:
            b0, b1 = await self.reader.readexactly(2)
            assert b0 & 0x80, "server sent a fragment"
            assert b0 & 0x70 == 0, "RSV bits set"
            assert b1 & 0x80 == 0, "server frame is masked"
            n = b1 & 0x7F
            if n == 126:
                (n,) = struct.unpack("!H", await self.reader.readexactly(2))
            elif n == 127:
                (n,) = struct.unpack("!Q", await self.reader.readexactly(8))
            return b0 & 0x0F, await self.reader.readexactly(n)

        return await asyncio.wait_for(frame(), TIMEOUT)

    async def recv_json(self) -> dict[str, object]:
        opcode, payload = await self.recv()
        assert opcode == ws.Opcode.TEXT, (opcode, payload)
        message = json.loads(payload.decode("utf-8"))
        SERVER_MESSAGES.validate(message)
        return message

    async def recv_close(self) -> int:
        opcode, payload = await self.recv()
        assert opcode == ws.Opcode.CLOSE, (opcode, payload)
        assert len(payload) >= 2
        return struct.unpack("!H", payload[:2])[0]

    async def at_eof(self) -> bool:
        data = await asyncio.wait_for(self.reader.read(), TIMEOUT)
        return data == b""

    def drop(self) -> None:
        self.writer.transport.abort()


async def greet(client: WsClient) -> None:
    """hello, then welcome and the two follow messages of RecordingApp."""
    assert (await client.hello())["type"] == "welcome"
    await client.recv_json()
    await client.recv_json()


async def until(condition: Callable[[], bool]) -> None:
    for _ in range(int(TIMEOUT / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    assert condition()


def run(
    tmp_path: Path,
    scenario: Callable[[Harness], Awaitable[None]],
    *,
    app: object | None = None,
    ids: dict[str, str] | None = None,
    devices: tuple[tuple[str, str, str], ...] = ((NODE, "ipad", "input"),),
    static_root: Path | None = None,
    **options: float,
) -> None:
    allow = tmp_path / "devices.json"
    write_allow(allow, *devices)
    root = static_root
    if root is None:
        root = tmp_path / "static"
        root.mkdir(exist_ok=True)
        (root / "index.html").write_text("<h1>ok</h1>\n", encoding="utf-8")
    whois = FakeWhois({PEER: NODE} if ids is None else ids)
    application = RecordingApp() if app is None else app

    async def main() -> None:
        srv = server.Server(
            origin=ORIGIN,
            whois=whois,
            allow_list=auth.AllowListFile(allow),
            app=application,  # type: ignore[arg-type]
            static_root=root,
            **options,
        )
        harness = Harness(srv, whois, allow, application)
        try:
            await scenario(harness)
        finally:
            for task in harness.tasks:
                task.cancel()
            await asyncio.gather(*harness.tasks, return_exceptions=True)

    asyncio.run(main())


GET = b"GET / HTTP/1.1\r\nHost: h\r\n\r\n"


def test_get_serves_the_index(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        status, headers, body = await h.http(GET)
        assert status == 200
        assert body == b"<h1>ok</h1>\n"
        assert headers["content-type"] == "text/html; charset=utf-8"
        assert headers["content-length"] == str(len(body))
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["connection"] == "close"
        assert h.whois.calls == [PEER]

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    ("target", "content_type", "body"),
    [
        (b"/app.js", "text/javascript; charset=utf-8", b"export {};\n"),
        (b"/sub/x.css?v=1", "text/css; charset=utf-8", b"a{}\n"),
    ],
)
def test_static_files_get_their_content_type(
    tmp_path: Path, static: Path, target: bytes, content_type: str, body: bytes
) -> None:
    async def scenario(h: Harness) -> None:
        status, headers, got = await h.http(b"GET " + target + b" HTTP/1.1\r\n\r\n")
        assert (status, got) == (200, body)
        assert headers["content-type"] == content_type

    run(tmp_path, scenario, static_root=static)


def test_head_sends_the_headers_only(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        status, headers, body = await h.http(b"HEAD / HTTP/1.1\r\n\r\n")
        assert (status, body) == (200, b"")
        assert headers["content-length"] == "12"

    run(tmp_path, scenario)


def test_each_connection_answers_one_request(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        reader, writer = await h.open()
        writer.write(GET + GET)
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), TIMEOUT)
        assert data.count(b"HTTP/1.1 200 OK") == 1

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    "request_head",
    [
        GET,
        b"GET /ws HTTP/1.1\r\n\r\n",
        b"GET /missing.js HTTP/1.1\r\n\r\n",
        b"POST / HTTP/1.1\r\n\r\n",
        b"GET / HTTP/1.1\r\nOrigin: https://evil.example\r\n\r\n",
    ],
)
def test_an_unknown_device_gets_403_whatever_it_asks(
    tmp_path: Path, request_head: bytes
) -> None:
    async def scenario(h: Harness) -> None:
        status, headers, body = await h.http(request_head)
        assert status == 403
        assert headers["content-type"] == "text/plain; charset=utf-8"
        assert h.whois.calls == [PEER]

    run(tmp_path, scenario, ids={})


def assert_plain_error(status: int, headers: dict[str, str], body: bytes) -> None:
    assert headers["content-type"] == "text/plain; charset=utf-8"
    assert body == (HTTPStatus(status).phrase + "\n").encode()


@pytest.mark.parametrize(
    ("raw", "status", "ids"),
    [
        (b"GET / HTTP/1.0\r\n\r\n", 400, None),
        (GET, 403, {}),
        (b"GET /missing.js HTTP/1.1\r\n\r\n", 404, None),
        (b"POST / HTTP/1.1\r\n\r\n", 405, None),
        (
            (
                "GET /ws HTTP/1.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Origin: {ORIGIN}\r\nSec-WebSocket-Key: {KEY}\r\n"
                "Sec-WebSocket-Version: 12\r\n\r\n"
            ).encode(),
            426,
            None,
        ),
    ],
)
def test_error_responses_are_short_plain_text(
    tmp_path: Path, raw: bytes, status: int, ids: dict[str, str] | None
) -> None:
    async def scenario(h: Harness) -> None:
        got, headers, body = await h.http(raw)
        assert got == status
        assert_plain_error(status, headers, body)

    run(tmp_path, scenario, ids=ids)


def test_a_device_off_the_list_gets_403(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        status, _, _ = await h.http(GET)
        assert status == 403

    run(tmp_path, scenario, ids={PEER: OTHER})


def test_each_request_reads_the_current_list(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        assert (await h.http(GET))[0] == 200
        write_allow(h.allow)
        assert (await h.http(GET))[0] == 403
        write_allow(h.allow, (NODE, "ipad", "view"))
        assert (await h.http(GET))[0] == 200

    run(tmp_path, scenario)


def test_the_403_body_says_nothing_about_the_request(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        status, _, body = await h.http(
            b"GET /SECRETPATH HTTP/1.1\r\nX-Token: SECRETVALUE\r\n\r\n"
        )
        assert status == 403
        assert b"SECRET" not in body
        assert body == b"Forbidden\n"
        assert PEER.encode() not in body
        assert NODE.encode() not in body

    run(tmp_path, scenario, ids={PEER: OTHER})


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "OPTIONS", "PATCH"])
def test_other_methods_get_405(tmp_path: Path, method: str) -> None:
    async def scenario(h: Harness) -> None:
        status, headers, _ = await h.http(f"{method} / HTTP/1.1\r\n\r\n".encode())
        assert status == 405
        assert headers["allow"] == "GET, HEAD"

    run(tmp_path, scenario)


def test_a_page_request_with_another_origin_gets_403(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        status, _, _ = await h.http(
            b"GET / HTTP/1.1\r\nOrigin: https://evil.example:8443\r\n\r\n"
        )
        assert status == 403
        status, _, _ = await h.http(
            f"GET / HTTP/1.1\r\nOrigin: {ORIGIN}\r\n\r\n".encode()
        )
        assert status == 200

    run(tmp_path, scenario)


def test_a_missing_file_gets_404(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        for target in (b"/missing.js", b"/../devices.json", b"/devices.json"):
            status, _, _ = await h.http(b"GET " + target + b" HTTP/1.1\r\n\r\n")
            assert status == 404

    run(tmp_path, scenario)


def test_a_bad_head_gets_400_before_whois(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        status, _, _ = await h.http(b"GET / HTTP/1.0\r\n\r\n")
        assert status == 400
        assert h.whois.calls == []

    run(tmp_path, scenario)


def padded_head(total: int, end: bytes) -> bytes:
    """A GET head of exactly total bytes that ends with end."""
    start = b"GET / HTTP/1.1\r\nX-Fill: "
    return start + b"a" * (total - len(start) - len(end)) + end


def test_a_head_of_exactly_the_limit_is_taken(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        raw = padded_head(server.MAX_REQUEST_HEAD, b"\r\n\r\n")
        assert len(raw) == server.MAX_REQUEST_HEAD
        status, _, _ = await h.http(raw)
        assert status == 200

    run(tmp_path, scenario)


def test_a_head_that_fills_the_limit_without_a_blank_line_gets_431(
    tmp_path: Path,
) -> None:
    # Exactly the limit is sent, so nothing is left unread when the server
    # hangs up; it must answer at once, not after request_timeout.
    async def scenario(h: Harness) -> None:
        reader, writer = await h.open()
        writer.write(padded_head(server.MAX_REQUEST_HEAD, b"\r\n"))
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), TIMEOUT)
        assert parse_response(data)[0] == 431
        assert_plain_error(*parse_response(data))
        assert h.whois.calls == []

    run(tmp_path, scenario, request_timeout=30.0)


def test_a_slow_head_gets_408(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        reader, writer = await h.open()
        writer.write(b"GET / HTTP/1.1\r\n")
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), TIMEOUT)
        assert parse_response(data)[0] == 408
        assert_plain_error(*parse_response(data))
        assert h.whois.calls == []

    run(tmp_path, scenario, request_timeout=0.2)


def test_a_connection_closed_before_the_blank_line_gets_no_answer(
    tmp_path: Path,
) -> None:
    async def scenario(h: Harness) -> None:
        reader, writer = await h.open()
        writer.write(b"GET / HTTP/1.1\r\n")
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), TIMEOUT) == b""
        assert h.whois.calls == []

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    "origin", [None, "https://evil.example:8443", f"https://{HOST}", "null"]
)
def test_the_upgrade_needs_the_server_origin(
    tmp_path: Path, origin: str | None
) -> None:
    async def scenario(h: Harness) -> None:
        lines = [
            "GET /ws HTTP/1.1",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {KEY}",
            "Sec-WebSocket-Version: 13",
        ]
        if origin is not None:
            lines.append(f"Origin: {origin}")
        status, _, _ = await h.http(("\r\n".join(lines) + "\r\n\r\n").encode())
        assert status == 403

    run(tmp_path, scenario)


def test_any_request_to_the_websocket_path_needs_the_origin(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        status, _, _ = await h.http(b"GET /ws?x=1 HTTP/1.1\r\n\r\n")
        assert status == 403

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    ("extra", "status"),
    [
        ("Sec-WebSocket-Version: 12\r\n", 426),
        ("", 400),
    ],
)
def test_a_bad_upgrade_gets_the_handshake_status(
    tmp_path: Path, extra: str, status: int
) -> None:
    async def scenario(h: Harness) -> None:
        raw = (
            "GET /ws HTTP/1.1\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Origin: {ORIGIN}\r\n"
            + (f"Sec-WebSocket-Key: {KEY}\r\n" + extra if extra else "")
            + "\r\n"
        )
        got, _, _ = await h.http(raw.encode())
        assert got == status

    run(tmp_path, scenario)


def test_hello_gets_welcome_then_the_follow_messages(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await client.send_text(hello(features=["zoom"]))
        welcome = await client.recv_json()
        assert welcome == {
            "type": "welcome",
            "protocol": {"major": 1, "minor": 1},
            "conn_gen": 1,
            "device": {"name": "ipad", "permission": "input"},
            "input_locked": True,
            "events": {"stream_gen": 3, "mode": "replay", "from_seq": 7},
        }
        assert await client.recv_json() == {
            "type": "event",
            "stream_gen": 3,
            "seq": 8,
            "kind": "input_lock",
            "input_locked": True,
        }
        assert (await client.recv_json())["seq"] == 9
        app = h.app
        assert isinstance(app, RecordingApp)
        assert app.hellos == [(1, Hello(1, 0, ("zoom",), None))]

    run(tmp_path, scenario)


def test_each_connection_gets_the_next_generation(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        first = await h.ws()
        second = await h.ws()
        assert (await second.hello())["conn_gen"] == 2
        assert (await first.hello())["conn_gen"] == 1
        assert sorted(h.server.connections) == [1, 2]

    run(tmp_path, scenario)


def test_the_welcome_names_a_view_device(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        assert (await client.hello())["device"] == {"name": "탭", "permission": "view"}

    run(tmp_path, scenario, devices=((NODE, "탭", "view"),))


def test_the_skeleton_application_sends_an_empty_snapshot(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        welcome = await client.hello()
        assert welcome["input_locked"] is False
        assert welcome["events"] == {"stream_gen": 1, "mode": "snapshot", "from_seq": 0}
        assert await client.recv_json() == {
            "type": "snapshot",
            "stream_gen": 1,
            "seq": 0,
            "canvases": {},
            "input_locked": False,
        }
        await client.send_json({"type": "term_close", "instance": "i1"})
        error = await client.recv_json()
        assert error == {
            "type": "error",
            "code": "bad_message",
            "message": "not supported yet",
        }
        await client.send_json({"type": "snapshot_request"})
        assert (await client.recv_json())["code"] == "bad_message"

    run(tmp_path, scenario, app=SkeletonApplication())


def test_the_skeleton_on_close_does_nothing() -> None:
    client, writer = make_client()
    SkeletonApplication().on_close(client)
    assert writer.data == b""


def test_another_major_gets_the_error_and_4001(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await client.send_text(hello(protocol={"major": 2, "minor": 3}, x=1))
        error = await client.recv_json()
        assert error["code"] == "protocol_major_mismatch"
        assert error["server_protocol"] == {"major": 1, "minor": 1}
        assert await client.recv_close() == 4001
        await client.send(client_frame(ws.Opcode.CLOSE, close_payload(4001)))
        assert await client.at_eof()
        app = h.app
        assert isinstance(app, RecordingApp)
        await asyncio.sleep(0.05)
        assert app.hellos == [] and app.closed == []

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    "first",
    [
        client_frame(ws.Opcode.TEXT, b"not json"),
        client_frame(ws.Opcode.TEXT, hello(features=["Zoom"]).encode()),
        client_frame(ws.Opcode.TEXT, b'{"type": "term_ack"}'),
        client_frame(ws.Opcode.BINARY, hello().encode()),
    ],
)
def test_a_bad_first_message_gets_bad_message_and_1008(
    tmp_path: Path, first: bytes
) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await client.send(first)
        assert (await client.recv_json())["code"] == "bad_message"
        assert await client.recv_close() == server.CLOSE_POLICY
        app = h.app
        assert isinstance(app, RecordingApp)
        assert app.hellos == []

    run(tmp_path, scenario)


def test_no_hello_in_time_closes_with_1008(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        assert await client.recv_close() == server.CLOSE_POLICY

    run(tmp_path, scenario, hello_timeout=0.2)


def test_a_ping_before_hello_is_answered_and_does_not_count(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await client.send(client_frame(ws.Opcode.PING, b"p"))
        assert await client.recv() == (ws.Opcode.PONG, b"p")
        assert (await client.hello())["type"] == "welcome"

    run(tmp_path, scenario)


def test_messages_after_welcome_go_to_the_application(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        ack = json.loads((EXAMPLES / "client.term_ack.json").read_text())
        await client.send_json(ack)
        assert await client.recv_json() == server.error_message("view_only", "echo")
        app = h.app
        assert isinstance(app, RecordingApp)
        assert app.messages == [(1, ack)]

    run(tmp_path, scenario, app=RecordingApp(reply=True))


@pytest.mark.parametrize(
    "frame",
    [
        client_frame(ws.Opcode.TEXT, b"{broken"),
        client_frame(ws.Opcode.TEXT, b'{"type": "unknown_type"}'),
        client_frame(ws.Opcode.TEXT, hello().encode()),
        client_frame(ws.Opcode.TEXT, b"[1]"),
        client_frame(ws.Opcode.BINARY, b"\x00\x01"),
    ],
)
def test_a_bad_later_message_gets_bad_message_and_the_connection_stays(
    tmp_path: Path, frame: bytes
) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        await client.send(frame)
        assert (await client.recv_json())["code"] == "bad_message"
        await client.send_json({"type": "snapshot_request"})
        await until(lambda: len(app.messages) == 1)
        assert app.messages == [(1, {"type": "snapshot_request"})]

    app = RecordingApp()
    run(tmp_path, scenario, app=app)


def test_an_oversized_message_closes_with_4003_and_no_error(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        big = b'{"type":"term_input","x":"' + b"a" * server.LIMITS.max_message + b'"}'
        # The length in the frame head is enough to refuse it; sending only
        # the head keeps the test free of a broken pipe when the server hangs up.
        frame = client_frame(ws.Opcode.TEXT, big)
        await client.send(frame[:14])
        assert await client.recv_close() == 4003
        assert await client.at_eof()
        await until(lambda: app.closed == [1])
        assert h.server.connections == {}

    app = RecordingApp()
    run(tmp_path, scenario, app=app)


def test_fragments_over_the_message_limit_close_with_4003(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        part = b"a" * 65000
        await client.send(client_frame(ws.Opcode.TEXT, part, fin=False))
        await client.send(client_frame(ws.Opcode.CONTINUATION, part, fin=False))
        # 130000 bytes so far; the head of a 2000-byte fragment passes
        # max_message (131072). Only the head is sent, as above.
        last = client_frame(ws.Opcode.CONTINUATION, b"a" * 2000)
        await client.send(last[:4])
        assert await client.recv_close() == 4003

    run(tmp_path, scenario)


def test_more_fragments_than_the_limit_close_with_4003(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        count = server.LIMITS.max_fragments
        frames = [client_frame(ws.Opcode.TEXT, b"a", fin=False)]
        frames += [
            client_frame(ws.Opcode.CONTINUATION, b"a", fin=False) for _ in range(count)
        ]
        await client.send(b"".join(frames))
        assert await client.recv_close() == 4003
        assert app.messages == []

    app = RecordingApp()
    run(tmp_path, scenario, app=app)


def test_a_message_at_the_limit_is_taken(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        prefix = b'{"type":"term_input","x":"'
        size = server.LIMITS.max_message - len(prefix) - 2
        await client.send(client_frame(ws.Opcode.TEXT, prefix + b"a" * size + b'"}'))
        await until(lambda: len(app.messages) == 1)

    app = RecordingApp()
    run(tmp_path, scenario, app=app)


def test_an_unmasked_frame_closes_with_4003(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await client.send(client_frame(ws.Opcode.TEXT, hello().encode(), masked=False))
        assert await client.recv_close() == 4003

    run(tmp_path, scenario)


def test_a_client_close_is_answered_and_on_close_runs_once(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        await client.send(client_frame(ws.Opcode.CLOSE, close_payload(1000)))
        assert await client.recv_close() == 1000
        assert await client.at_eof()
        await until(lambda: app.closed == [1])
        assert h.server.connections == {}
        await asyncio.sleep(0.05)
        assert app.closed == [1]

    app = RecordingApp()
    run(tmp_path, scenario, app=app)


def test_a_dropped_connection_runs_on_close_once(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        client.drop()
        await until(lambda: app.closed == [1])
        assert h.server.connections == {}

    app = RecordingApp()
    run(tmp_path, scenario, app=app)


def test_a_connection_that_never_said_hello_gets_no_on_close(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        assert 1 in h.server.connections
        client.drop()
        await until(lambda: h.server.connections == {})
        await asyncio.sleep(0.05)
        assert app.closed == []

    app = RecordingApp()
    run(tmp_path, scenario, app=app)


def test_the_server_waits_for_the_close_answer_then_hangs_up(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await client.send_text("not json")
        await client.recv_json()
        assert await client.recv_close() == server.CLOSE_POLICY
        # No close answer: the server keeps the connection for close_timeout,
        # then hangs up.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(client.reader.read(1), 0.2)
        assert await client.at_eof()

    run(tmp_path, scenario, close_timeout=1.0)


def test_a_peer_that_hangs_up_after_the_server_close_is_not_waited_for(
    tmp_path: Path,
) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        write_allow(h.allow)
        await h.server.recheck_once()
        assert await client.recv_close() == 4000
        client.drop()
        # close_timeout is far longer than until() waits.
        await until(lambda: h.server.connections == {})
        await until(lambda: app.closed == [1])

    app = RecordingApp()
    run(tmp_path, scenario, app=app, close_timeout=60.0)


def test_recheck_closes_a_revoked_device_with_4000(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        kept = await h.ws()
        await greet(kept)
        write_allow(h.allow, (OTHER, "mac", "input"))
        h.whois.ids[PEER] = OTHER
        other = await h.ws()
        await greet(other)
        await h.server.recheck_once()
        assert await kept.recv_close() == 4000
        await kept.send(client_frame(ws.Opcode.CLOSE, close_payload(4000)))
        assert await kept.at_eof()
        await until(lambda: list(h.server.connections) == [2])
        await until(lambda: app.closed == [1])
        await other.send_json({"type": "snapshot_request"})
        await until(lambda: app.messages == [(2, {"type": "snapshot_request"})])

    app = RecordingApp()
    run(tmp_path, scenario, app=app)


@pytest.mark.parametrize("access", ["view", "input"])
def test_recheck_closes_a_device_whose_access_changed(
    tmp_path: Path, access: str
) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        changed = "view" if access == "input" else "input"
        write_allow(h.allow, (NODE, "ipad", changed))
        await h.server.recheck_once()
        assert await client.recv_close() == 4000

    run(tmp_path, scenario, devices=((NODE, "ipad", access),))


def test_recheck_also_covers_a_connection_before_hello(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        write_allow(h.allow)
        await h.server.recheck_once()
        assert await client.recv_close() == 4000

    run(tmp_path, scenario)


def test_recheck_keeps_listed_devices(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        await h.server.recheck_once()
        await client.send_json({"type": "snapshot_request"})
        await until(lambda: len(app.messages) == 1)

    app = RecordingApp()
    run(tmp_path, scenario, app=app)


def test_recheck_loop_runs_every_period(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        first = await h.ws()
        await greet(first)
        h.whois.ids[PEER] = OTHER
        second = await h.ws()
        await greet(second)
        loop = asyncio.create_task(h.server.recheck_loop())
        try:
            write_allow(h.allow, (OTHER, "mac", "input"))
            assert await first.recv_close() == 4000
            # A loop that stops after one recheck would miss this one.
            write_allow(h.allow)
            assert await second.recv_close() == 4000
            assert not loop.done()
        finally:
            loop.cancel()

    run(
        tmp_path,
        scenario,
        devices=((NODE, "ipad", "input"), (OTHER, "mac", "input")),
        recheck_seconds=0.05,
    )


def test_recheck_with_a_broken_list_closes_everyone(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        h.allow.write_text("{not json", encoding="utf-8")
        await h.server.recheck_once()
        assert await client.recv_close() == 4000

    run(tmp_path, scenario)


def test_connections_cannot_be_changed_from_outside(tmp_path: Path) -> None:
    async def scenario(h: Harness) -> None:
        await h.ws()
        view = h.server.connections
        with pytest.raises(TypeError):
            view[5] = view[1]  # type: ignore[index]

    run(tmp_path, scenario)


# --- serve() -----------------------------------------------------------------


class Started(Exception):
    pass


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    async def start_server(handler: object, **kwargs: object) -> object:
        calls.append({"handler": handler, **kwargs})
        raise Started

    monkeypatch.setattr(asyncio, "start_server", start_server)
    return calls


def config(tmp_path: Path, **values: object) -> ServerConfig:
    fields: dict[str, object] = {
        "address": "100.64.0.9",
        "port": 8443,
        "host": HOST,
        "cert_file": tmp_path / "c.pem",
        "key_file": tmp_path / "k.pem",
        "allow_list": tmp_path / "devices.json",
    }
    fields.update(values)
    return ServerConfig(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "values",
    [
        {"address": "0.0.0.0"},
        {"address": "127.0.0.1"},
        {"address": "::"},
        {"host": "Mac.ts.net"},
        {"port": 0},
        {"port": True},
    ],
)
def test_serve_refuses_a_bad_config_before_opening_anything(
    tmp_path: Path,
    started: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    values: dict[str, object],
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(
        server, "make_ssl_context", lambda c, k: opened.append("ssl") or None
    )
    monkeypatch.setattr(
        auth, "read_credentials", lambda *a: opened.append("credentials") or None
    )
    with pytest.raises(ServerConfigError):
        asyncio.run(server.serve(config(tmp_path, **values)))
    assert started == []
    assert opened == []


def test_serve_binds_only_the_checked_address_with_tls(
    tmp_path: Path, started: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    context = object()
    ssl_calls: list[tuple[Path, Path]] = []

    def make(cert: Path, key: Path) -> object:
        ssl_calls.append((cert, key))
        return context

    monkeypatch.setattr(server, "make_ssl_context", make)
    monkeypatch.setattr(
        auth, "read_credentials", lambda *a: auth.Credentials(41112, "pw")
    )
    with pytest.raises(Started):
        asyncio.run(
            server.serve(config(tmp_path, address="FD7A:115C:A1E0::9", port=9443))
        )
    assert ssl_calls == [(tmp_path / "c.pem", tmp_path / "k.pem")]
    assert len(started) == 1
    call = started[0]
    assert call["host"] == "fd7a:115c:a1e0::9"
    assert call["port"] == 9443
    assert call["ssl"] is context
    assert call["ssl_handshake_timeout"] == server.REQUEST_TIMEOUT
    handler = call["handler"]
    assert getattr(handler, "__name__", None) == "handle"
    srv = handler.__self__  # type: ignore[attr-defined]
    assert isinstance(srv, server.Server)
    assert srv.origin == f"https://{HOST}:9443"
    assert isinstance(srv.whois, auth.WhoisClient)
    assert isinstance(srv.allow_list, auth.AllowListFile)
    assert isinstance(srv.app, SkeletonApplication)


class FakeListener:
    """What start_server returns; serve_forever ends the test once the loop runs."""

    def __init__(self, looping: list[object]) -> None:
        self.looping = looping

    async def __aenter__(self) -> FakeListener:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None

    async def serve_forever(self) -> None:
        await until(lambda: bool(self.looping))
        raise Started


def leaves(error: BaseException) -> list[type[BaseException]]:
    if isinstance(error, BaseExceptionGroup):
        return [kind for inner in error.exceptions for kind in leaves(inner)]
    return [type(error)]


def test_serve_runs_the_recheck_loop_with_serve_forever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looping: list[object] = []
    handlers: list[object] = []

    async def start_server(handler: object, **kwargs: object) -> FakeListener:
        handlers.append(handler)
        return FakeListener(looping)

    async def recheck_loop(self: server.Server) -> None:
        looping.append(self)
        await asyncio.sleep(TIMEOUT)
        raise AssertionError("serve_forever did not run beside recheck_loop")

    monkeypatch.setattr(asyncio, "start_server", start_server)
    monkeypatch.setattr(server.Server, "recheck_loop", recheck_loop)
    monkeypatch.setattr(server, "make_ssl_context", lambda c, k: object())
    monkeypatch.setattr(
        auth, "read_credentials", lambda *a: auth.Credentials(41112, "pw")
    )
    allow = tmp_path / "devices.json"
    write_allow(allow, (NODE, "ipad", "input"))
    with pytest.raises(BaseException) as caught:
        asyncio.run(server.serve(config(tmp_path)))
    assert leaves(caught.value) == [Started]
    srv = handlers[0].__self__  # type: ignore[attr-defined]
    assert looping == [srv]
    # The server reads the list named in the config.
    assert srv.allow_list.current() == auth.parse_allow_list(allow.read_text())


def test_serve_uses_the_given_application(
    tmp_path: Path, started: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "make_ssl_context", lambda c, k: object())
    monkeypatch.setattr(
        auth, "read_credentials", lambda *a: auth.Credentials(41112, "pw")
    )
    app = RecordingApp()
    with pytest.raises(Started):
        asyncio.run(server.serve(config(tmp_path), app=app))  # type: ignore[arg-type]
    assert started[0]["handler"].__self__.app is app  # type: ignore[attr-defined]


def test_serve_runs_the_background_beside_the_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looping: list[object] = []
    ran: list[str] = []

    async def start_server(handler: object, **kwargs: object) -> FakeListener:
        return FakeListener(looping)

    async def recheck_loop(self: server.Server) -> None:
        await asyncio.sleep(TIMEOUT)

    async def first() -> None:
        ran.append("first")
        await asyncio.sleep(TIMEOUT)

    async def second() -> None:
        ran.append("second")
        looping.append(True)
        await asyncio.sleep(TIMEOUT)

    monkeypatch.setattr(asyncio, "start_server", start_server)
    monkeypatch.setattr(server.Server, "recheck_loop", recheck_loop)
    monkeypatch.setattr(server, "make_ssl_context", lambda c, k: object())
    monkeypatch.setattr(
        auth, "read_credentials", lambda *a: auth.Credentials(41112, "pw")
    )
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            server.serve(
                config(tmp_path), app=RecordingApp(), background=(first, second)
            )  # type: ignore[arg-type]
        )
    assert leaves(caught.value) == [Started]
    assert sorted(ran) == ["first", "second"]


def test_serve_stops_when_the_credentials_fail(
    tmp_path: Path, started: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "make_ssl_context", lambda c, k: object())

    def fail(*args: object) -> auth.Credentials:
        raise auth.WhoisError("no LocalAPI")

    monkeypatch.setattr(auth, "read_credentials", fail)
    with pytest.raises(auth.WhoisError):
        asyncio.run(server.serve(config(tmp_path)))
    assert started == []


# --- python -m rota.workspace ------------------------------------------------

ARGS = [
    "--address",
    "100.64.0.9",
    "--port",
    "8443",
    "--host",
    HOST,
    "--cert-file",
    "/etc/rota/ws.crt",
    "--key-file",
    "/etc/rota/ws.key",
    "--allow-list",
    "/var/rota/devices.json",
    "--tmux",
    "/opt/local/bin/tmux",
    "--tmux-socket",
    "/Users/u/.rota/tmux/workspace.sock",
    "--relay-socket",
    "/Users/u/.rota/relay/relay.sock",
    "--state-dir",
    "/Users/u/.rota/workspace",
]


@pytest.fixture
def fake_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """app.build without a state file: the ARGS paths do not exist here."""
    from rota.workspace import app as app_module
    from rota.workspace import contract

    class App:
        def on_contract(self, changes: object) -> None:
            return None

        async def run(self, stop: asyncio.Event) -> None:
            return None

    monkeypatch.setattr(
        app_module, "build", lambda cfg: (App(), contract.ContractView())
    )


def main_module() -> object:
    from rota.workspace import __main__ as module

    return module


def test_parse_args_builds_the_config() -> None:
    from rota.workspace.app import AppConfig

    module = main_module()
    assert module.parse_args(ARGS) == (  # type: ignore[attr-defined]
        ServerConfig(
            address="100.64.0.9",
            port=8443,
            host=HOST,
            cert_file=Path("/etc/rota/ws.crt"),
            key_file=Path("/etc/rota/ws.key"),
            allow_list=Path("/var/rota/devices.json"),
        ),
        AppConfig(
            tmux=Path("/opt/local/bin/tmux"),
            tmux_socket=Path("/Users/u/.rota/tmux/workspace.sock"),
            relay_socket=Path("/Users/u/.rota/relay/relay.sock"),
            state_dir=Path("/Users/u/.rota/workspace"),
        ),
    )


@pytest.mark.parametrize("drop", range(0, len(ARGS), 2))
def test_parse_args_needs_every_option(drop: int) -> None:
    module = main_module()
    args = ARGS[:drop] + ARGS[drop + 2 :]
    with pytest.raises(SystemExit) as caught:
        module.parse_args(args)  # type: ignore[attr-defined]
    assert caught.value.code == 2


def test_parse_args_needs_an_integer_port() -> None:
    module = main_module()
    args = list(ARGS)
    args[3] = "eighty"
    with pytest.raises(SystemExit) as caught:
        module.parse_args(args)  # type: ignore[attr-defined]
    assert caught.value.code == 2


def test_main_runs_serve_with_the_app_and_its_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rota.workspace import app as app_module
    from rota.workspace import contract

    module = main_module()
    built: list[object] = []
    view = contract.ContractView()

    class App:
        def on_contract(self, changes: object) -> None:
            return None

        async def run(self, stop: asyncio.Event) -> None:
            built.append(("run", stop))

    fake_app = App()

    def build(cfg: object) -> tuple[object, object]:
        built.append(cfg)
        return fake_app, view

    follows: list[tuple[object, ...]] = []

    async def follow(
        path: Path, got_view: object, on_change: object, *, stop: asyncio.Event
    ) -> None:
        follows.append((path, got_view, on_change, stop))

    seen: list[tuple[object, object, int]] = []

    async def serve(
        cfg: ServerConfig, *, app: object = None, background: tuple = ()
    ) -> None:
        for start in background:
            await start()
        seen.append((cfg, app, len(background)))

    monkeypatch.setattr(app_module, "build", build)
    monkeypatch.setattr(contract, "follow", follow)
    monkeypatch.setattr(server, "serve", serve)
    assert module.main(ARGS) == 0  # type: ignore[attr-defined]
    server_config, app_config = module.parse_args(ARGS)  # type: ignore[attr-defined]
    assert seen == [(server_config, fake_app, 2)]
    assert built[0] == app_config
    [(path, got_view, on_change, stop)] = follows
    assert path == Path("/Users/u/.rota/relay/relay.sock")
    assert got_view is view
    assert on_change == fake_app.on_contract
    assert ("run", stop) in built
    assert isinstance(stop, asyncio.Event)


def test_main_reports_a_state_save_failure_with_64(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from rota.workspace import app as app_module
    from rota.workspace import state

    module = main_module()

    def build(cfg: object) -> object:
        raise state.SaveError("cannot write the state file")

    monkeypatch.setattr(app_module, "build", build)
    assert module.main(ARGS) == 64  # type: ignore[attr-defined]
    assert capsys.readouterr().err.startswith("rota workspace: ")


@pytest.mark.usefixtures("fake_build")
def test_main_reports_a_bad_config_with_64(
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = main_module()
    args = list(ARGS)
    args[1] = "0.0.0.0"
    assert module.main(args) == 64  # type: ignore[attr-defined]
    err = capsys.readouterr().err
    assert err.startswith("rota workspace: ")
    assert err.count("\n") == 1


@pytest.mark.usefixtures("fake_build")
def test_main_reports_a_credentials_failure_with_64(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = main_module()
    monkeypatch.setattr(server, "make_ssl_context", lambda c, k: object())

    def fail(*args: object) -> auth.Credentials:
        raise auth.WhoisError("LocalAPI credentials unavailable")

    monkeypatch.setattr(auth, "read_credentials", fail)
    assert module.main(ARGS) == 64  # type: ignore[attr-defined]
    assert capsys.readouterr().err.startswith("rota workspace: ")


@pytest.mark.parametrize(
    ("errors", "code"),
    [
        ([RuntimeError("relay gone")], 70),
        ([OSError("relay gone"), ServerConfigError("bad")], 70),
        ([ServerConfigError("relay gone")], 64),
        ([ServerConfigError("relay gone"), auth.WhoisError("no LocalAPI")], 64),
    ],
)
@pytest.mark.usefixtures("fake_build")
def test_main_reports_a_background_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    errors: list[Exception],
    code: int,
) -> None:
    module = main_module()

    async def serve(
        cfg: ServerConfig, *, app: object = None, background: tuple = ()
    ) -> None:
        raise ExceptionGroup("serve", [ExceptionGroup("inner", errors)])

    monkeypatch.setattr(server, "serve", serve)
    assert module.main(ARGS) == code  # type: ignore[attr-defined]
    assert capsys.readouterr().err == "rota workspace: relay gone\n"


@pytest.mark.parametrize(
    "leaves",
    [[KeyboardInterrupt()], [KeyboardInterrupt(), KeyboardInterrupt()]],
)
@pytest.mark.usefixtures("fake_build")
def test_main_returns_0_when_every_background_leaf_is_an_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    leaves: list[BaseException],
) -> None:
    module = main_module()

    async def serve(
        cfg: ServerConfig, *, app: object = None, background: tuple = ()
    ) -> None:
        raise BaseExceptionGroup("serve", [BaseExceptionGroup("inner", leaves)])

    monkeypatch.setattr(server, "serve", serve)
    assert module.main(ARGS) == 0  # type: ignore[attr-defined]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("leaves", "code"),
    [
        ([KeyboardInterrupt(), RuntimeError("relay gone")], 70),
        ([RuntimeError("relay gone"), KeyboardInterrupt()], 70),
        ([KeyboardInterrupt(), ServerConfigError("relay gone")], 64),
        (
            [ServerConfigError("relay gone"), KeyboardInterrupt(), OSError("x")],
            70,
        ),
    ],
)
@pytest.mark.usefixtures("fake_build")
def test_main_reports_the_failure_beside_an_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    leaves: list[BaseException],
    code: int,
) -> None:
    module = main_module()

    async def serve(
        cfg: ServerConfig, *, app: object = None, background: tuple = ()
    ) -> None:
        raise BaseExceptionGroup("serve", [BaseExceptionGroup("inner", leaves)])

    monkeypatch.setattr(server, "serve", serve)
    assert module.main(ARGS) == code  # type: ignore[attr-defined]
    assert capsys.readouterr().err == "rota workspace: relay gone\n"


@pytest.mark.usefixtures("fake_build")
def test_main_returns_0_on_keyboard_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    module = main_module()

    def interrupted(coroutine: object) -> None:
        coroutine.close()  # type: ignore[attr-defined]
        raise KeyboardInterrupt

    monkeypatch.setattr(asyncio, "run", interrupted)
    assert module.main(ARGS) == 0  # type: ignore[attr-defined]


# --- boundaries --------------------------------------------------------------


def workspace_imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module == "rota.workspace":
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "rota.workspace."
        ):
            names.add(node.module.removeprefix("rota.workspace."))  # type: ignore[union-attr]
        elif isinstance(node, ast.ImportFrom) and node.level:
            names.update([node.module] if node.module else [a.name for a in node.names])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("rota.workspace."):
                    names.add(alias.name.removeprefix("rota.workspace."))
    return names


def test_the_server_imports_only_auth_and_websocket_from_the_package() -> None:
    assert workspace_imports(SERVER_SOURCE) <= {"auth", "websocket"}


def test_main_imports_only_what_starts_the_server() -> None:
    path = SERVER_SOURCE.parent / "__main__.py"
    assert workspace_imports(path) <= {
        "app",
        "auth",
        "contract",
        "server",
        "state",
        "websocket",
    }


def test_the_protocol_minor_version_is_1() -> None:
    assert server.PROTOCOL_MAJOR == 1
    assert server.PROTOCOL_MINOR == 1


def test_the_server_never_names_the_rota_config() -> None:
    for name in ("server.py", "__main__.py"):
        text = (SERVER_SOURCE.parent / name).read_text(encoding="utf-8")
        assert ".rota/config" not in text
        assert "ROTA_HOME" not in text
        assert "/Library/Tailscale" not in text


def test_the_server_starts_no_process() -> None:
    tree = ast.parse(SERVER_SOURCE.read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert not imported & {"subprocess", "os", "pty", "urllib.request", "http.client"}


# --- bounded HTTP writes and finished connections (m-ws-server-late, #921) ---


class StuckTransport:
    def __init__(self) -> None:
        self.aborted = 0

    def abort(self) -> None:
        self.aborted += 1


class StuckWriter:
    """A writer whose drain waits until released, or raises `error`."""

    def __init__(self, *, stuck: bool = True, error: Exception | None = None) -> None:
        self.data = bytearray()
        self.transport = StuckTransport()
        self.stuck = stuck
        self.error = error

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        if self.error is not None:
            raise self.error
        if self.stuck:
            await asyncio.Event().wait()


def test_write_timeout_default() -> None:
    assert server.WRITE_TIMEOUT == 10.0


def test_send_response_aborts_a_reader_that_never_reads() -> None:
    writer = StuckWriter()

    async def main() -> bool:
        return await server.send_response(writer, b"answer", timeout=0.05)  # type: ignore[arg-type]

    assert asyncio.run(main()) is False
    assert bytes(writer.data) == b"answer"
    assert writer.transport.aborted == 1


def test_send_response_returns_true_once_drained() -> None:
    writer = StuckWriter(stuck=False)

    async def main() -> bool:
        return await server.send_response(writer, b"answer", timeout=0.05)  # type: ignore[arg-type]

    assert asyncio.run(main()) is True
    assert bytes(writer.data) == b"answer"
    assert writer.transport.aborted == 0


def test_send_response_leaves_other_errors_to_the_caller() -> None:
    writer = StuckWriter(error=ConnectionResetError("gone"))

    async def main() -> bool:
        return await server.send_response(writer, b"answer", timeout=0.05)  # type: ignore[arg-type]

    with pytest.raises(ConnectionResetError):
        asyncio.run(main())
    assert writer.transport.aborted == 0


def test_http_responses_go_through_send_response_with_the_write_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = server.send_response
    seen: list[tuple[int, float]] = []

    async def spy(writer: asyncio.StreamWriter, data: bytes, *, timeout: float) -> bool:
        seen.append((int(data.split(b" ", 2)[1]), timeout))
        return await real(writer, data, timeout=timeout)

    monkeypatch.setattr(server, "send_response", spy)

    async def scenario(h: Harness) -> None:
        status, _, body = await h.http(GET)
        assert (status, body) == (200, b"<h1>ok</h1>\n")
        status, _, _ = await h.http(b"GET /missing.html HTTP/1.1\r\nHost: h\r\n\r\n")
        assert status == 404
        status, _, _ = await h.http(b"POST / HTTP/1.1\r\nHost: h\r\n\r\n")
        assert status == 405
        status, _, _ = await h.http(b"BAD\r\n\r\n")
        assert status == 400

    run(tmp_path, scenario, write_timeout=0.7)
    assert seen == [(200, 0.7), (404, 0.7), (405, 0.7), (400, 0.7)]


def test_a_static_file_nobody_reads_ends_the_connection(tmp_path: Path) -> None:
    root = tmp_path / "big"
    root.mkdir()
    (root / "index.html").write_bytes(b"x" * (8 << 20))

    async def scenario(h: Harness) -> None:
        reader, writer = await h.open()
        writer.write(GET)
        await writer.drain()
        # Never read: the server must give up after write_timeout.
        await until(lambda: h.tasks[0].done())
        assert h.tasks[0].exception() is None
        writer.transport.abort()

    run(tmp_path, scenario, static_root=root, write_timeout=0.3)


def make_bare_client() -> tuple[Client, FakeWriter, ws.Connection, list[int]]:
    writer = FakeWriter()
    connection = ws.Connection(server.LIMITS)
    client = Client(7, DEVICE, "100.64.0.9", connection, writer)  # type: ignore[arg-type]
    hooks: list[int] = []
    client._on_closing = lambda: hooks.append(1)
    return client, writer, connection, hooks


def test_a_new_client_has_not_ended() -> None:
    client, _, _, _ = make_bare_client()
    assert client.ended is False


def test_end_marks_the_client_ended_and_may_repeat() -> None:
    client, writer, connection, hooks = make_bare_client()
    client.end()
    client.end()
    assert client.ended is True
    assert connection.state == "open"
    assert bytes(writer.data) == b""
    assert hooks == []


def test_an_ended_client_ignores_every_late_call() -> None:
    client, writer, connection, hooks = make_bare_client()
    connection.send_text("queued before the end")
    client.end()
    client.flush()
    client.send({"type": "error"})
    client.send_binary(b"late")
    client.close(1000, "late")
    assert bytes(writer.data) == b""
    assert connection.state == "open"
    assert hooks == []


def test_a_full_transport_after_the_end_closes_nothing() -> None:
    client, writer, connection, hooks = make_bare_client()
    writer.transport.buffered = server.LIMITS.max_send_queue + 1
    client.end()
    client.send({"type": "error"})
    assert connection.state == "open"
    assert hooks == []


def test_a_live_client_still_closes_through_its_hook() -> None:
    client, writer, connection, hooks = make_bare_client()
    client.close(1000, "bye")
    assert hooks == [1]
    assert connection.state != "open"
    assert writer.frames()[0][1] == ws.Opcode.CLOSE


@dataclass
class KeepingApp(RecordingApp):
    kept: list[Client] = field(default_factory=list)
    ended_at_close: list[bool] = field(default_factory=list)

    def on_hello(self, client: Client, hello: Hello) -> Welcome:
        self.kept.append(client)
        return super().on_hello(client, hello)

    def on_close(self, client: Client) -> None:
        self.ended_at_close.append(client.ended)
        super().on_close(client)


@pytest.mark.parametrize("how", ["drop", "close"])
def test_a_finished_connection_ends_its_client_before_on_close(
    tmp_path: Path, how: str
) -> None:
    async def scenario(h: Harness) -> None:
        client = await h.ws()
        await greet(client)
        [kept] = app.kept
        assert kept.ended is False
        if how == "drop":
            client.drop()
        else:
            await client.send(client_frame(ws.Opcode.CLOSE, close_payload(1000)))
            assert await client.recv_close() == 1000
        await until(lambda: app.closed == [1])
        assert app.ended_at_close == [True]
        assert kept.ended is True
        # Late calls from the application do nothing and raise nothing.
        kept.send({"type": "error"})
        kept.send_binary(b"late")
        kept.close(1000, "late")
        kept.flush()
        assert h.server.connections == {}

    app = KeepingApp()
    run(tmp_path, scenario, app=app)
