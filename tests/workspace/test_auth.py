"""Workspace device authentication (m-ws-auth, technical design 4.15).

The LocalAPI is replaced by a fake connection factory shaped after the
2026-12-09 whois measurement on Tailscale 1.104.7: 200 with Node, UserProfile
and CapMap and a string Node.StableID, 401 without auth, 404 outside the
tailnet, 400 for a bad address.
"""

import ast
import base64
import http.client
import inspect
import json
import os
import time
import traceback
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from rota.workspace import auth
from rota.workspace.auth import (
    AllowList,
    AllowListFile,
    AuthError,
    Credentials,
    Device,
    WhoisClient,
    WhoisError,
)

PASSWORD = "pw-SENTINEL-71"
TOKEN = base64.b64encode(b":" + PASSWORD.encode()).decode()
CREDS = Credentials(port=49389, password=PASSWORD)
PEER = "100.101.102.103"
STABLE = "nAbc123CNTRL"
WIN = Device(STABLE, "windows", "input")
IPAD = Device("nIpad456CNTRL", "ipad", "view")


def whois_body(stable_id: object = STABLE) -> bytes:
    return json.dumps(
        {
            "Node": {"ID": 7, "StableID": stable_id, "Name": "pc.example.ts.net."},
            "UserProfile": {"ID": 1, "LoginName": "user@example.com"},
            "CapMap": {},
        }
    ).encode()


# --- fake LocalAPI -------------------------------------------------------------


class FakeResponse:
    def __init__(
        self,
        status: int,
        body: bytes,
        read_error: Exception | None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._read_error = read_error
        self.headers = dict(headers or {})
        self.reads: list[int | None] = []

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self.headers.get(name, default)

    def read(self, amt: int | None = None) -> bytes:
        self.reads.append(amt)
        if self._read_error is not None:
            raise self._read_error
        return self._body if amt is None or amt < 0 else self._body[:amt]


class FakeConnection:
    def __init__(self, server: FakeLocalAPI, host: str, port: int, timeout: float):
        self.server = server
        self.host, self.port, self.timeout = host, port, timeout
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.responses: list[FakeResponse] = []
        self.closed = False

    def request(
        self,
        method: str,
        url: str,
        body: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        assert body is None
        self.requests.append((method, url, dict(headers or {})))
        if self.server.request_error is not None:
            raise self.server.request_error

    def getresponse(self) -> FakeResponse:
        if self.server.on_response is not None:
            self.server.on_response()
        if self.server.response_error is not None:
            raise self.server.response_error
        answer = (
            self.server.answers.pop(0) if self.server.answers else (200, whois_body())
        )
        status, body = answer[0], answer[1]
        headers = answer[2] if len(answer) > 2 else None
        response = FakeResponse(status, body, self.server.read_error, headers)
        self.responses.append(response)
        return response

    def close(self) -> None:
        self.closed = True


type Answer = tuple[int, bytes] | tuple[int, bytes, dict[str, str]]


class FakeLocalAPI:
    """A connection factory with the signature WhoisClient calls."""

    def __init__(self, *answers: Answer) -> None:
        self.answers: list[Answer] = list(answers)
        self.connections: list[FakeConnection] = []
        self.connect_error: Exception | None = None
        self.request_error: Exception | None = None
        self.response_error: Exception | None = None
        self.read_error: Exception | None = None
        self.on_response: Callable[[], None] | None = None

    def __call__(self, host: str, port: int, *, timeout: float) -> FakeConnection:
        if self.connect_error is not None:
            raise self.connect_error
        conn = FakeConnection(self, host, port, timeout)
        self.connections.append(conn)
        return conn

    @property
    def urls(self) -> list[str]:
        return [url for c in self.connections for _, url, _ in c.requests]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def client(api: FakeLocalAPI, clock: Clock | None = None) -> WhoisClient:
    return WhoisClient(CREDS, connect=api, clock=clock or Clock())


def assert_no_secret(err: BaseException, password: str = PASSWORD) -> None:
    """No secret in the error, and no chained error that a traceback would show."""
    token = base64.b64encode(b":" + password.encode()).decode()
    text = str(err) + repr(err) + repr(err.args)
    text += "".join(traceback.format_exception(err))
    assert password not in text
    assert token not in text
    assert err.__cause__ is None
    assert err.__context__ is None or err.__suppress_context__


def assert_whois_only(api: FakeLocalAPI, creds: Credentials = CREDS) -> None:
    """Every connection and request went to the whois path, as specified."""
    token = base64.b64encode(b":" + creds.password.encode()).decode()
    for conn in api.connections:
        assert (conn.host, conn.port, conn.timeout) == ("127.0.0.1", creds.port, 2.0)
        assert len(conn.requests) <= 1
        assert conn.closed
        for method, url, headers in conn.requests:
            assert method == "GET"
            assert url.startswith("/localapi/v0/whois?addr=")
            assert headers == {
                "Authorization": "Basic " + token,
                "Sec-Tailscale": "localapi",
            }
        for response in conn.responses:
            assert response.reads in ([], [auth.MAX_WHOIS_BYTES + 1])


# --- credentials ---------------------------------------------------------------


def tailscale_dir(
    tmp_path: Path, port: str = "49389", password: str | None = PASSWORD
) -> Path:
    os.symlink(port, tmp_path / "ipnport")
    if password is not None:
        (tmp_path / f"sameuserproof-{port}").write_text(password + "\n")
    return tmp_path


def test_read_credentials_follows_the_port_link_and_strips_the_password(
    tmp_path: Path,
) -> None:
    creds = auth.read_credentials(tailscale_dir(tmp_path))
    assert creds == Credentials(port=49389, password=PASSWORD)
    assert PASSWORD not in repr(creds)


def test_the_default_tailscale_dir() -> None:
    assert auth.TAILSCALE_DIR == Path("/Library/Tailscale")
    default = inspect.signature(auth.read_credentials).parameters["tailscale_dir"]
    assert default.default == auth.TAILSCALE_DIR


@pytest.mark.parametrize(
    ("link", "port"), [("1", 1), ("65535", 65535), ("00001", 1), ("08080", 8080)]
)
def test_read_credentials_accepts_ports_at_the_edges(
    tmp_path: Path, link: str, port: int
) -> None:
    # The password file is named after the link text, leading zeros kept.
    assert auth.read_credentials(tailscale_dir(tmp_path, link)) == Credentials(
        port, PASSWORD
    )


@pytest.mark.parametrize(
    "port",
    [
        "0",
        "00000",
        "65536",
        "000001",
        "-1",
        "49389x",
        "",
        "4 9",
        "49389\n",
        " 49389",
        "٤٩٣٨٩",
        "+443",
    ],
)
def test_read_credentials_refuses_a_bad_port_link(tmp_path: Path, port: str) -> None:
    if port:
        os.symlink(port, tmp_path / "ipnport")
        (tmp_path / f"sameuserproof-{port}").write_text(PASSWORD)
    with pytest.raises(WhoisError) as info:
        auth.read_credentials(tmp_path)
    assert_no_secret(info.value)


def test_read_credentials_strips_leading_and_trailing_whitespace(
    tmp_path: Path,
) -> None:
    tailscale_dir(tmp_path, password=None)
    (tmp_path / "sameuserproof-49389").write_text(" \t" + PASSWORD + " \r\n")
    assert auth.read_credentials(tmp_path).password == PASSWORD


@pytest.mark.parametrize("kind", ["directory", "bad_utf8", "unreadable"])
def test_read_credentials_refuses_an_unreadable_password(
    tmp_path: Path, kind: str
) -> None:
    tailscale_dir(tmp_path, password=None)
    proof = tmp_path / "sameuserproof-49389"
    if kind == "directory":
        proof.mkdir()
    elif kind == "bad_utf8":
        proof.write_bytes(b"\xff\xfe" + PASSWORD.encode())
    else:
        proof.write_text(PASSWORD)
        proof.chmod(0)
    try:
        with pytest.raises(WhoisError) as info:
            auth.read_credentials(tmp_path)
    finally:
        if proof.is_file():
            proof.chmod(0o600)
    assert_no_secret(info.value)


def test_read_credentials_refuses_an_unreadable_directory(tmp_path: Path) -> None:
    tailscale_dir(tmp_path)
    tmp_path.chmod(0o600)  # no search permission: readlink fails
    try:
        with pytest.raises(WhoisError) as info:
            auth.read_credentials(tmp_path)
    finally:
        tmp_path.chmod(0o700)
    assert_no_secret(info.value)


def test_read_credentials_refuses_a_regular_file_for_the_port(tmp_path: Path) -> None:
    (tmp_path / "ipnport").write_text("49389")
    (tmp_path / "sameuserproof-49389").write_text(PASSWORD)
    with pytest.raises(WhoisError):
        auth.read_credentials(tmp_path)


@pytest.mark.parametrize("password", [None, "", "  \n"])
def test_read_credentials_refuses_a_missing_or_empty_password(
    tmp_path: Path, password: str | None
) -> None:
    with pytest.raises(WhoisError) as info:
        auth.read_credentials(tailscale_dir(tmp_path, password=password))
    assert_no_secret(info.value)


def test_auth_errors_answer_403() -> None:
    assert issubclass(WhoisError, AuthError)
    assert AuthError.status == 403


# --- whois -----------------------------------------------------------------------


def test_whois_sends_one_get_to_the_whois_path_and_returns_the_stable_id() -> None:
    api = FakeLocalAPI()
    assert client(api).stable_id(PEER) == STABLE
    assert len(api.connections) == 1
    conn = api.connections[0]
    assert (conn.host, conn.port, conn.timeout) == ("127.0.0.1", 49389, 2.0)
    assert conn.requests == [
        (
            "GET",
            "/localapi/v0/whois?addr=100.101.102.103",
            {"Authorization": "Basic " + TOKEN, "Sec-Tailscale": "localapi"},
        )
    ]
    assert conn.closed
    assert conn.responses[0].reads == [auth.MAX_WHOIS_BYTES + 1]


def test_whois_uses_the_given_credentials() -> None:
    other = Credentials(port=41641, password="other-SENTINEL-22")
    api = FakeLocalAPI()
    assert WhoisClient(other, connect=api, clock=Clock()).stable_id(PEER) == STABLE
    assert len(api.urls) == 1
    assert_whois_only(api, other)


def test_whois_quotes_and_normalizes_an_ipv6_address() -> None:
    api = FakeLocalAPI()
    assert client(api).stable_id("FD7A:115C:A1E0:0:0:0:0:1") == STABLE
    assert api.urls == ["/localapi/v0/whois?addr=fd7a%3A115c%3Aa1e0%3A%3A1"]
    assert_whois_only(api)


def test_whois_ignores_proxy_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://proxy.invalid:3128")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    api = FakeLocalAPI()
    assert client(api).stable_id(PEER) == STABLE
    assert len(api.connections) == 1
    assert_whois_only(api)


@pytest.mark.parametrize(
    "addr",
    [
        "100.64.0.0",
        "100.127.255.255",
        "fd7a:115c:a1e0::",
        "fd7a:115c:a1e0:ffff:ffff:ffff:ffff:ffff",
    ],
)
def test_whois_accepts_the_edges_of_the_tailscale_ranges(addr: str) -> None:
    api = FakeLocalAPI()
    assert client(api).stable_id(addr) == STABLE
    assert len(api.urls) == 1


@pytest.mark.parametrize(
    "addr",
    [
        "100.63.255.255",
        "100.128.0.0",
        "192.168.1.10",
        "127.0.0.1",
        "::1",
        "::ffff:100.64.0.1",
        "fd7a:115c:a1e1::1",
        "fd7a:115c:a1df:ffff:ffff:ffff:ffff:ffff",
        "fd7a:115c:a1e0::1%en0",
        "[fd7a:115c:a1e0::1]",
        " 100.64.0.1",
        "100.64.0.1 ",
        "100.64.0.1:443",
        "100.064.0.1",
        "100.64.0.1/32",
        "100.64.0.1&addr=1.2.3.4",
        "not-an-ip",
        "",
    ],
)
def test_whois_refuses_an_address_outside_tailscale_without_calling(addr: str) -> None:
    api = FakeLocalAPI()
    with pytest.raises(WhoisError):
        client(api).stable_id(addr)
    assert api.connections == []


@pytest.mark.parametrize("status", [301, 302, 307, 308, 400, 401, 403, 404, 500, 204])
def test_whois_refuses_any_status_but_200_and_follows_no_redirect(status: int) -> None:
    location = {"Location": "http://127.0.0.1:41112/localapi/v0/prefs"}
    api = FakeLocalAPI((status, b"peer not found\n", location))
    with pytest.raises(WhoisError) as info:
        client(api).stable_id(PEER)
    assert len(api.connections) == 1
    assert len(api.urls) == 1
    assert api.connections[0].closed
    assert_whois_only(api)
    assert_no_secret(info.value)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"\xff\xfe",
        b"",
        b"null",
        b"7",
        b"[]",
        b"{}",
        json.dumps({"Node": "x"}).encode(),
        json.dumps({"Node": None}).encode(),
        json.dumps({"Node": [{"StableID": STABLE}]}).encode(),
        json.dumps({"Node": {}}).encode(),
        whois_body(""),
        whois_body(123),
        whois_body(None),
        whois_body(True),
        whois_body({"id": STABLE}),
        whois_body(["n1"]),
    ],
)
def test_whois_refuses_a_body_without_a_stable_id(body: bytes) -> None:
    api = FakeLocalAPI((200, body))
    with pytest.raises(WhoisError) as info:
        client(api).stable_id(PEER)
    assert len(api.connections) == 1
    assert len(api.urls) == 1
    assert_whois_only(api)
    assert_no_secret(info.value)


def test_whois_reads_only_node_stable_id() -> None:
    body = json.dumps(
        {
            "Node": {"StableID": "nOnly9", "ID": 3, "Key": "nodekey:x"},
            "UserProfile": {"ID": 1, "LoginName": STABLE},
            "CapMap": None,
            "StableID": STABLE,
        }
    ).encode()
    assert client(FakeLocalAPI((200, body))).stable_id(PEER) == "nOnly9"


def padded(size: int) -> bytes:
    body = whois_body()
    return body[:-1] + b" " * (size - len(body)) + b"}"


def test_whois_accepts_a_body_of_exactly_the_limit() -> None:
    body = padded(auth.MAX_WHOIS_BYTES)
    assert len(body) == 1 << 20
    api = FakeLocalAPI((200, body))
    assert client(api).stable_id(PEER) == STABLE
    assert api.connections[0].responses[0].reads == [auth.MAX_WHOIS_BYTES + 1]
    assert_whois_only(api)


def test_whois_refuses_a_body_over_the_limit() -> None:
    api = FakeLocalAPI((200, padded(auth.MAX_WHOIS_BYTES + 1)))
    with pytest.raises(WhoisError) as info:
        client(api).stable_id(PEER)
    assert len(api.connections) == 1
    assert api.connections[0].responses[0].reads == [auth.MAX_WHOIS_BYTES + 1]
    assert_whois_only(api)
    assert_no_secret(info.value)


@pytest.mark.parametrize(
    "stage", ["connect_error", "request_error", "response_error", "read_error"]
)
@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(61, "refused"),
        TimeoutError("timed out"),
        http.client.RemoteDisconnected("closed"),
        http.client.IncompleteRead(b""),
        OSError("secret " + PASSWORD + " " + TOKEN),
        http.client.HTTPException("secret " + PASSWORD + " " + TOKEN),
    ],
    ids=["refused", "timeout", "disconnected", "incomplete", "os_leak", "http_leak"],
)
def test_whois_turns_transport_failures_into_whois_error(
    stage: str, error: Exception
) -> None:
    api = FakeLocalAPI()
    setattr(api, stage, error)
    with pytest.raises(WhoisError) as info:
        client(api).stable_id(PEER)
    if stage == "connect_error":
        assert api.connections == []
    else:
        assert len(api.connections) == 1
        assert len(api.urls) == 1
    assert_whois_only(api)
    assert_no_secret(info.value)


def test_whois_reuses_a_success_for_five_seconds() -> None:
    api, clock = FakeLocalAPI(), Clock()
    whois = client(api, clock)
    assert whois.stable_id(PEER) == STABLE
    clock.now += 4.9
    assert whois.stable_id(PEER) == STABLE
    assert len(api.urls) == 1
    clock.now += 0.1
    assert whois.stable_id(PEER) == STABLE
    assert len(api.urls) == 2


def test_whois_caches_each_address_with_its_own_stable_id() -> None:
    other = "100.101.102.104"
    api, clock = (
        FakeLocalAPI((200, whois_body("nOne")), (200, whois_body("nTwo"))),
        Clock(),
    )
    whois = client(api, clock)
    assert whois.stable_id(PEER) == "nOne"
    assert whois.stable_id(other) == "nTwo"
    clock.now += 1.0
    assert whois.stable_id(other) == "nTwo"
    assert whois.stable_id(PEER) == "nOne"
    assert len(api.urls) == 2


def test_whois_returns_the_new_stable_id_after_expiry() -> None:
    api, clock = (
        FakeLocalAPI((200, whois_body("nOld")), (200, whois_body("nNew"))),
        Clock(),
    )
    whois = client(api, clock)
    assert whois.stable_id(PEER) == "nOld"
    clock.now += 5.0
    assert whois.stable_id(PEER) == "nNew"
    clock.now += 4.9
    assert whois.stable_id(PEER) == "nNew"
    assert len(api.urls) == 2


@pytest.mark.parametrize("failure", ["status", "body", "read_error"])
def test_whois_never_serves_an_expired_success_after_a_failure(failure: str) -> None:
    api, clock = FakeLocalAPI(), Clock()
    whois = client(api, clock)
    assert whois.stable_id(PEER) == STABLE
    clock.now += 5.0
    if failure == "status":
        api.answers.append((404, b"peer not found\n"))
    elif failure == "body":
        api.answers.append((200, b"not json"))
    else:
        api.read_error = TimeoutError("timed out")
    with pytest.raises(WhoisError):
        whois.stable_id(PEER)
    api.read_error = None
    api.answers.append((200, whois_body("nBack")))
    assert whois.stable_id(PEER) == "nBack"
    assert len(api.urls) == 3


def test_whois_times_the_cache_from_the_end_of_the_lookup() -> None:
    api, clock = FakeLocalAPI(), Clock()

    def slow() -> None:
        clock.now += 1.0

    api.on_response = slow
    whois = client(api, clock)
    assert whois.stable_id(PEER) == STABLE  # stored at 1001.0
    api.on_response = None
    clock.now = 1005.5
    assert whois.stable_id(PEER) == STABLE
    assert len(api.urls) == 1
    clock.now = 1006.0
    assert whois.stable_id(PEER) == STABLE
    assert len(api.urls) == 2


def test_whois_never_reuses_a_failure() -> None:
    api = FakeLocalAPI((404, b"peer not found\n"), (200, whois_body()))
    whois = client(api)
    with pytest.raises(WhoisError):
        whois.stable_id(PEER)
    assert whois.stable_id(PEER) == STABLE
    assert len(api.urls) == 2


def test_whois_keys_the_cache_by_the_normalized_address() -> None:
    api = FakeLocalAPI()
    whois = client(api)
    whois.stable_id("fd7a:115c:a1e0::1")
    whois.stable_id("FD7A:115C:A1E0:0:0:0:0:1")
    whois.stable_id(PEER)
    assert len(api.urls) == 2


def test_whois_cache_drops_the_first_inserted_entry_past_64() -> None:
    api = FakeLocalAPI()
    whois = client(api)
    addrs = [f"100.100.0.{i}" for i in range(65)]
    for addr in addrs[:64]:
        whois.stable_id(addr)
    whois.stable_id(addrs[0])  # a hit does not move it
    assert len(api.urls) == 64
    whois.stable_id(addrs[64])
    assert len(api.urls) == 65
    whois.stable_id(addrs[1])  # still cached
    assert len(api.urls) == 65
    whois.stable_id(addrs[0])  # dropped when the 65th came in
    assert len(api.urls) == 66


def test_whois_defaults_are_http_client_and_the_monotonic_clock() -> None:
    params = inspect.signature(WhoisClient).parameters
    assert params["connect"].default is http.client.HTTPConnection
    assert params["clock"].default is time.monotonic
    assert (auth.WHOIS_TIMEOUT, auth.CACHE_SECONDS, auth.CACHE_ENTRIES) == (
        2.0,
        5.0,
        64,
    )
    assert auth.MAX_WHOIS_BYTES == 1 << 20
    assert auth.RECHECK_SECONDS == 2.0


# --- allow list ------------------------------------------------------------------


def allow_text(devices: list[object], **top: object) -> str:
    return json.dumps({"version": 1, "devices": devices, **top})


def test_parse_allow_list_reads_devices_with_view_as_the_default() -> None:
    text = allow_text(
        [
            {"stable_id": STABLE, "name": "windows", "access": "input"},
            {"stable_id": "nIpad456CNTRL", "name": "ipad"},
        ]
    )
    assert auth.parse_allow_list(text) == AllowList((WIN, IPAD))


def test_an_empty_allow_list_is_valid() -> None:
    assert auth.parse_allow_list(allow_text([])) == AllowList(())


def test_the_longest_id_and_name_are_accepted() -> None:
    device = {"stable_id": "n" * 128, "name": "가" * 64, "access": "view"}
    parsed = auth.parse_allow_list(allow_text([device]))
    assert parsed == AllowList((Device("n" * 128, "가" * 64, "view"),))


def test_the_shortest_ids_and_the_ascii_edges_are_accepted() -> None:
    devices = [
        {"stable_id": "!", "name": "a"},
        {"stable_id": "~", "name": "b c"},
        {"stable_id": "n", "name": "ä"},
    ]
    assert auth.parse_allow_list(allow_text(devices)) == AllowList(
        (Device("!", "a", "view"), Device("~", "b c", "view"), Device("n", "ä", "view"))
    )


def test_ids_differ_by_case_and_names_may_repeat() -> None:
    devices = [{"stable_id": "nAbc", "name": "pc"}, {"stable_id": "nabc", "name": "pc"}]
    allow = auth.parse_allow_list(allow_text(devices))
    assert allow == AllowList(
        (Device("nAbc", "pc", "view"), Device("nabc", "pc", "view"))
    )
    assert allow.find("NABC") is None


GOOD = {"stable_id": STABLE, "name": "windows"}

BAD_ALLOW_LISTS = {
    "not_json": "{",
    "list": "[]",
    "version_2": json.dumps({"version": 2, "devices": []}),
    "version_true": json.dumps({"version": True, "devices": []}),
    "version_text": json.dumps({"version": "1", "devices": []}),
    "version_float": '{"version": 1.0, "devices": []}',
    "no_version": json.dumps({"devices": []}),
    "no_devices": json.dumps({"version": 1}),
    "devices_not_list": json.dumps({"version": 1, "devices": {}}),
    "devices_null": json.dumps({"version": 1, "devices": None}),
    "devices_text": json.dumps({"version": 1, "devices": "nAbc"}),
    "top_null": "null",
    "top_number": "1",
    "empty_text": "",
    "extra_top_key": allow_text([], owner="me"),
    "device_not_object": allow_text(["nAbc"]),
    "no_stable_id": allow_text([{"name": "x"}]),
    "empty_stable_id": allow_text([{**GOOD, "stable_id": ""}]),
    "space_in_stable_id": allow_text([{**GOOD, "stable_id": "n Abc"}]),
    "tab_in_stable_id": allow_text([{**GOOD, "stable_id": "n\tAbc"}]),
    "nul_in_stable_id": allow_text([{**GOOD, "stable_id": "n\x00Abc"}]),
    "del_in_stable_id": allow_text([{**GOOD, "stable_id": "n\x7fAbc"}]),
    "c1_in_stable_id": allow_text([{**GOOD, "stable_id": "n\x80Abc"}]),
    "non_ascii_stable_id": allow_text([{**GOOD, "stable_id": "nÄbc"}]),
    "fullwidth_stable_id": allow_text([{**GOOD, "stable_id": "ｎAbc"}]),
    "long_stable_id": allow_text([{**GOOD, "stable_id": "n" * 129}]),
    "int_stable_id": allow_text([{**GOOD, "stable_id": 5}]),
    "null_stable_id": allow_text([{**GOOD, "stable_id": None}]),
    "no_name": allow_text([{"stable_id": STABLE}]),
    "empty_name": allow_text([{**GOOD, "name": ""}]),
    "long_name": allow_text([{**GOOD, "name": "a" * 65}]),
    "control_in_name": allow_text([{**GOOD, "name": "a\nb"}]),
    "nul_in_name": allow_text([{**GOOD, "name": "a\x00b"}]),
    "unit_separator_in_name": allow_text([{**GOOD, "name": "a\x1fb"}]),
    "del_in_name": allow_text([{**GOOD, "name": "a\x7fb"}]),
    "null_name": allow_text([{**GOOD, "name": None}]),
    "int_name": allow_text([{**GOOD, "name": 7}]),
    "list_name": allow_text([{**GOOD, "name": ["pc"]}]),
    "bad_access": allow_text([{**GOOD, "access": "admin"}]),
    "upper_access": allow_text([{**GOOD, "access": "Input"}]),
    "null_access": allow_text([{**GOOD, "access": None}]),
    "extra_device_key": allow_text([{**GOOD, "os": "windows"}]),
    "duplicate_id": allow_text([GOOD, {**GOOD, "name": "other"}]),
    "good_then_bad": allow_text([GOOD, {"stable_id": "nIpad", "name": ""}]),
}


@pytest.mark.parametrize("name", sorted(BAD_ALLOW_LISTS))
def test_parse_allow_list_refuses_a_bad_file(name: str) -> None:
    with pytest.raises(ValueError):
        auth.parse_allow_list(BAD_ALLOW_LISTS[name])


def test_allow_list_find() -> None:
    allow = AllowList((WIN, IPAD))
    assert allow.find(STABLE) == WIN
    assert allow.find("nIpad456CNTRL") == IPAD
    assert allow.find("nOther") is None
    assert AllowList().find(STABLE) is None


def write_allow(path: Path, devices: list[object]) -> None:
    path.write_text(allow_text(devices))


def test_allow_list_file_reads_the_file(tmp_path: Path) -> None:
    path = tmp_path / "allow.json"
    write_allow(path, [{"stable_id": STABLE, "name": "windows", "access": "input"}])
    assert AllowListFile(path).current() == AllowList((WIN,))


@pytest.mark.parametrize("content", [None, "{", allow_text([{"name": "x"}])])
def test_a_missing_or_bad_allow_list_file_allows_nobody(
    tmp_path: Path, content: str | None
) -> None:
    path = tmp_path / "allow.json"
    if content is not None:
        path.write_text(content)
    assert AllowListFile(path).current() == AllowList(())


def test_a_directory_in_place_of_the_file_allows_nobody(tmp_path: Path) -> None:
    (tmp_path / "allow.json").mkdir()
    assert AllowListFile(tmp_path / "allow.json").current() == AllowList(())


def test_allow_list_file_follows_a_change_and_a_removal(tmp_path: Path) -> None:
    path = tmp_path / "allow.json"
    write_allow(path, [{"stable_id": STABLE, "name": "windows", "access": "input"}])
    watched = AllowListFile(path)
    assert watched.current() == AllowList((WIN,))
    write_allow(path, [])
    assert watched.current() == AllowList(())
    write_allow(path, [{"stable_id": STABLE, "name": "windows", "access": "input"}])
    assert watched.current() == AllowList((WIN,))
    path.unlink()
    assert watched.current() == AllowList(())
    path.write_text("{")
    assert watched.current() == AllowList(())


def test_allow_list_file_sees_a_replaced_file_with_the_same_size_and_time(
    tmp_path: Path,
) -> None:
    path = tmp_path / "allow.json"
    write_allow(path, [{"stable_id": "nAAAA", "name": "a"}])
    watched = AllowListFile(path)
    assert watched.current() == AllowList((Device("nAAAA", "a", "view"),))
    before = path.stat()
    new = tmp_path / "allow.new"
    write_allow(new, [{"stable_id": "nBBBB", "name": "b"}])
    os.utime(new, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(new, path)
    assert path.stat().st_size == before.st_size
    assert watched.current() == AllowList((Device("nBBBB", "b", "view"),))


def test_allow_list_file_rereads_only_when_inode_size_or_time_change(
    tmp_path: Path,
) -> None:
    path = tmp_path / "allow.json"
    write_allow(path, [{"stable_id": "nAAAA", "name": "a"}])
    watched = AllowListFile(path)
    first = watched.current()
    before = path.stat()
    with path.open("r+") as f:  # same inode, same size
        f.write(allow_text([{"stable_id": "nBBBB", "name": "b"}]))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_ino == before.st_ino
    assert watched.current() == first


def test_allow_list_file_rereads_when_only_the_time_changes(tmp_path: Path) -> None:
    path = tmp_path / "allow.json"
    write_allow(path, [{"stable_id": "nAAAA", "name": "a"}])
    watched = AllowListFile(path)
    assert watched.current() == AllowList((Device("nAAAA", "a", "view"),))
    before = path.stat()
    with path.open("r+") as f:  # same inode, same size
        f.write(allow_text([{"stable_id": "nBBBB", "name": "b"}]))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    after = path.stat()
    assert (after.st_ino, after.st_size) == (before.st_ino, before.st_size)
    assert after.st_mtime_ns != before.st_mtime_ns
    assert watched.current() == AllowList((Device("nBBBB", "b", "view"),))


def break_allow_file(path: Path, kind: str) -> None:
    """Turn a good allow list file into a failure of one kind."""
    if kind == "malformed":
        path.write_text("{")
    elif kind == "duplicate":
        write_allow(path, [{"stable_id": STABLE, "name": "a"}] * 2)
    elif kind == "bad_utf8":
        path.write_bytes(b"\xff" + allow_text([]).encode())
    elif kind == "directory":
        path.unlink()
        path.mkdir()
    elif kind == "unreadable":
        write_allow(path, [{"stable_id": STABLE, "name": "renamed"}])
        path.chmod(0)
    elif kind == "stat_denied":
        path.parent.chmod(0o600)  # no search permission: stat fails
    else:
        raise AssertionError(kind)


def restore_allow_dir(path: Path) -> None:
    path.parent.chmod(0o700)
    if path.is_file():
        path.chmod(0o600)


@pytest.mark.parametrize(
    "kind",
    ["malformed", "duplicate", "bad_utf8", "directory", "unreadable", "stat_denied"],
)
def test_a_good_allow_list_that_breaks_allows_nobody(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "allow" / "allow.json"
    path.parent.mkdir()
    write_allow(path, [{"stable_id": STABLE, "name": "windows", "access": "input"}])
    watched = AllowListFile(path)
    assert watched.current() == AllowList((WIN,))
    break_allow_file(path, kind)
    try:
        allow = watched.current()
        again = watched.current()
    finally:
        restore_allow_dir(path)
    assert allow == AllowList(())
    assert again == AllowList(())
    with pytest.raises(AuthError):
        auth.authorize(FakeWhois(STABLE), allow, PEER)
    assert auth.recheck({"c1": STABLE}, allow) == ["c1"]


# --- Origin ----------------------------------------------------------------------

ORIGIN = "https://host.example.ts.net:8443"


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": ORIGIN},
        {"origin": ORIGIN},
        {"ORIGIN": "HTTPS://Host.Example.TS.net:8443"},
    ],
)
def test_check_origin_accepts_the_server_origin(
    headers: dict[str, str], required: bool
) -> None:
    assert auth.check_origin(headers, ORIGIN, required=required) is None


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize(
    "origin",
    [
        "https://host.example.ts.net",
        "https://host.example.ts.net:8444",
        "http://host.example.ts.net:8443",
        "https://host.example.ts.net:8443/",
        "https://evil.example:8443",
        "https://host.example.ts.net.evil.example:8443",
        "null",
        "",
        "httpſ://host.example.ts.net:8443",
        " https://host.example.ts.net:8443",
        "https://host.example.ts.net:8443 ",
        "https://host.example.ts.net:8443\t",
        "https://user@host.example.ts.net:8443",
        "https://host.example.ts.net:8443?x=1",
        "https://host.example.ts.net:8443/path",
        "https://host.example.ts.net:8443, https://host.example.ts.net:8443",
    ],
)
@pytest.mark.parametrize("name", ["Origin", "origin"])
def test_check_origin_refuses_another_origin(
    origin: str, required: bool, name: str
) -> None:
    with pytest.raises(AuthError) as info:
        auth.check_origin({name: origin}, ORIGIN, required=required)
    assert info.value.status == 403


WORK = "https://work.example.ts.net:8443"


@pytest.mark.parametrize("required", [True, False])
def test_check_origin_folds_ascii_case_only(required: bool) -> None:
    assert auth.check_origin({"Origin": WORK.upper()}, WORK, required=required) is None
    kelvin = WORK.replace("k", "K")  # KELVIN SIGN lowercases to "k"
    with pytest.raises(AuthError):
        auth.check_origin({"Origin": kelvin}, WORK, required=required)
    with pytest.raises(AuthError):
        auth.check_origin({"Origin": ORIGIN}, WORK, required=required)


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("second", [ORIGIN, "https://evil.example:8443"])
def test_check_origin_refuses_more_than_one_origin_header(
    required: bool, second: str
) -> None:
    with pytest.raises(AuthError):
        auth.check_origin(
            {"Origin": ORIGIN, "origin": second}, ORIGIN, required=required
        )


def test_a_missing_origin_is_refused_only_when_required() -> None:
    with pytest.raises(AuthError):
        auth.check_origin({"Host": "x"}, ORIGIN, required=True)
    assert auth.check_origin({"Host": "x"}, ORIGIN, required=False) is None


# --- authorize and recheck -------------------------------------------------------


class FakeWhois:
    def __init__(self, result: str | Exception) -> None:
        self.result = result
        self.calls: list[str] = []

    def stable_id(self, addr: str) -> str:
        self.calls.append(addr)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_authorize_returns_the_listed_device() -> None:
    whois = FakeWhois(STABLE)
    assert auth.authorize(whois, AllowList((IPAD, WIN)), PEER) == WIN
    assert whois.calls == [PEER]
    whois = FakeWhois("nIpad456CNTRL")
    assert auth.authorize(whois, AllowList((IPAD, WIN)), PEER) == IPAD
    assert whois.calls == [PEER]


@pytest.mark.parametrize(
    ("result", "allow"),
    [
        ("nOther", AllowList((WIN, IPAD))),
        (STABLE.lower(), AllowList((WIN, IPAD))),
        (STABLE, AllowList(())),
    ],
    ids=["not_listed", "other_case", "empty_list"],
)
def test_authorize_refuses_with_403(result: str, allow: AllowList) -> None:
    whois = FakeWhois(result)
    with pytest.raises(AuthError) as info:
        auth.authorize(whois, allow, PEER)
    assert type(info.value) is AuthError
    assert info.value.status == 403
    assert whois.calls == [PEER]


def test_authorize_raises_the_whois_error_itself() -> None:
    error = WhoisError("peer not found")
    whois = FakeWhois(error)
    with pytest.raises(WhoisError) as info:
        auth.authorize(whois, AllowList((WIN,)), PEER)
    assert info.value is error
    assert info.value.status == 403
    assert whois.calls == [PEER]


def test_recheck_lists_connections_whose_device_left_in_order() -> None:
    connections = {"c3": STABLE, "c1": "nIpad456CNTRL", "c2": STABLE, "c4": "nGone"}
    assert auth.recheck(connections, AllowList((IPAD,))) == ["c3", "c2", "c4"]
    assert auth.recheck(connections, AllowList(())) == ["c3", "c1", "c2", "c4"]
    assert auth.recheck({"c1": STABLE}, AllowList((WIN,))) == []
    assert auth.recheck({}, AllowList(())) == []


# --- whois path only -------------------------------------------------------------


FORBIDDEN_IMPORTS = {"urllib.request", "subprocess", "socket", "ssl"}


def imported_names(source: str) -> set[str]:
    """Every module a source imports, `from a import b` counted as a and a.b."""
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                imported |= {".".join(parts[: i + 1]) for i in range(len(parts))}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported |= {f"{node.module}.{alias.name}" for alias in node.names}
    return imported


@pytest.mark.parametrize(
    "source",
    [
        "import urllib.request",
        "from urllib import request",
        "from urllib.request import urlopen",
        "import socket as s",
        "from ssl import create_default_context",
        "def f():\n    import subprocess",
    ],
)
def test_the_import_scanner_sees_every_form(source: str) -> None:
    assert imported_names(source) & FORBIDDEN_IMPORTS


def test_the_module_names_no_other_localapi_path_and_no_other_http_client() -> None:
    source = inspect.getsource(auth)
    paths = {
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("/localapi")
    }
    assert paths == {"/localapi/v0/whois"}
    assert not imported_names(source) & FORBIDDEN_IMPORTS
    assert auth.WHOIS_PATH == "/localapi/v0/whois"
    assert auth.LOCALAPI_HOST == "127.0.0.1"
