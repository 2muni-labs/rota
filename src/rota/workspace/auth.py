"""Device authentication for the workspace server (technical design 4.15).

LocalAPI whois of the peer address, the StableID allow list, the Origin check
and the recheck of open connections. The LocalAPI password grants the whole
LocalAPI, so this module only ever sends GET /localapi/v0/whois, through
http.client: no redirects and no proxy variables.
"""

import base64
import http.client
import ipaddress
import json
import os
import re
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

TAILSCALE_DIR = Path("/Library/Tailscale")
LOCALAPI_HOST = "127.0.0.1"
WHOIS_PATH = "/localapi/v0/whois"
WHOIS_TIMEOUT = 2.0
MAX_WHOIS_BYTES = 1 << 20
CACHE_SECONDS = 5.0
CACHE_ENTRIES = 64
RECHECK_SECONDS = 2.0
TAILSCALE_NETWORKS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)

type Access = Literal["view", "input"]


class AuthError(Exception):
    """Refuse the request or the connection; the server answers 403."""

    status = 403


class WhoisError(AuthError):
    """The LocalAPI credentials or the whois lookup failed."""


@dataclass(frozen=True)
class Credentials:
    port: int
    password: str = field(repr=False)


@dataclass(frozen=True)
class Device:
    stable_id: str
    name: str
    access: Access


@dataclass(frozen=True)
class AllowList:
    devices: tuple[Device, ...] = ()

    def find(self, stable_id: str) -> Device | None:
        for device in self.devices:
            if device.stable_id == stable_id:
                return device
        return None


class StableIdSource(Protocol):
    def stable_id(self, addr: str) -> str: ...


_PORT_RE = re.compile(r"[0-9]{1,5}")
_STABLE_ID_RE = re.compile(r"[\x21-\x7e]{1,128}")
_NAME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_ACCESS_VALUES = ("view", "input")
_TOP_KEYS = frozenset({"version", "devices"})
_DEVICE_KEYS = frozenset({"stable_id", "name", "access"})


def read_credentials(tailscale_dir: Path = TAILSCALE_DIR) -> Credentials:
    try:
        link = os.readlink(tailscale_dir / "ipnport")
    except OSError:
        raise WhoisError("cannot read the LocalAPI port link") from None
    if not isinstance(link, str) or _PORT_RE.fullmatch(link) is None:
        raise WhoisError("the LocalAPI port link is not a port")
    port = int(link)
    if not 1 <= port <= 65535:
        raise WhoisError("the LocalAPI port is out of range")
    try:
        raw = (tailscale_dir / f"sameuserproof-{link}").read_bytes()
    except OSError:
        raise WhoisError("cannot read the LocalAPI password") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise WhoisError("the LocalAPI password is not UTF-8") from None
    password = text.strip()
    if not password:
        raise WhoisError("the LocalAPI password is empty")
    return Credentials(port=port, password=password)


class WhoisClient:
    def __init__(
        self,
        credentials: Credentials,
        *,
        connect: Callable[..., http.client.HTTPConnection] = http.client.HTTPConnection,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._port = credentials.port
        token = base64.b64encode((":" + credentials.password).encode()).decode()
        self._headers = {"Authorization": "Basic " + token, "Sec-Tailscale": "localapi"}
        self._connect = connect
        self._clock = clock
        self._cache: dict[str, tuple[str, float]] = {}

    def __repr__(self) -> str:
        return f"WhoisClient(port={self._port})"

    def stable_id(self, addr: str) -> str:
        if not isinstance(addr, str):
            raise WhoisError("the peer address is not a string")
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise WhoisError("the peer address is not an IP address") from None
        if getattr(ip, "scope_id", None) is not None:
            raise WhoisError("the peer address has a scope")
        if not any(ip in net for net in TAILSCALE_NETWORKS):
            raise WhoisError("the peer address is outside Tailscale")
        key = str(ip)
        cached = self._cache.get(key)
        if cached is not None:
            value, stored = cached
            if self._clock() - stored < CACHE_SECONDS:
                return value
            del self._cache[key]
        value = self._lookup(key)
        if len(self._cache) >= CACHE_ENTRIES:
            del self._cache[next(iter(self._cache))]
        self._cache[key] = (value, self._clock())
        return value

    def _lookup(self, key: str) -> str:
        url = WHOIS_PATH + "?addr=" + urllib.parse.quote(key, safe="")
        try:
            conn = self._connect(LOCALAPI_HOST, self._port, timeout=WHOIS_TIMEOUT)
        except OSError, http.client.HTTPException:
            raise WhoisError("cannot connect to the LocalAPI") from None
        try:
            conn.request("GET", url, headers=dict(self._headers))
            resp = conn.getresponse()
            status = resp.status
            body = resp.read(MAX_WHOIS_BYTES + 1) if status == 200 else b""
        except OSError, http.client.HTTPException:
            raise WhoisError("the whois lookup failed") from None
        finally:
            conn.close()
        if status != 200:
            raise WhoisError(f"whois answered {int(status)}")
        if len(body) > MAX_WHOIS_BYTES:
            raise WhoisError("the whois answer is too large")
        try:
            data = json.loads(body)
        except ValueError, RecursionError:
            raise WhoisError("the whois answer is not JSON") from None
        node = data.get("Node") if isinstance(data, dict) else None
        stable = node.get("StableID") if isinstance(node, dict) else None
        if not isinstance(stable, str) or not stable:
            raise WhoisError("the whois answer has no Node.StableID")
        return stable


def _parse_device(item: object) -> Device:
    if not isinstance(item, dict) or not set(item) <= _DEVICE_KEYS:
        raise ValueError("a device must be an object with known keys")
    stable_id = item.get("stable_id")
    if not isinstance(stable_id, str) or _STABLE_ID_RE.fullmatch(stable_id) is None:
        raise ValueError("bad stable_id")
    name = item.get("name")
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 64
        or _NAME_CONTROL_RE.search(name) is not None
    ):
        raise ValueError("bad name")
    access = item.get("access", "view")
    if not isinstance(access, str) or access not in _ACCESS_VALUES:
        raise ValueError("bad access")
    return Device(stable_id, name, access)  # type: ignore[arg-type]


def parse_allow_list(text: str) -> AllowList:
    try:
        data = json.loads(text)
    except RecursionError:
        raise ValueError("the allow list is nested too deeply") from None
    if not isinstance(data, dict) or set(data) != _TOP_KEYS:
        raise ValueError("the allow list must have exactly version and devices")
    version = data["version"]
    if type(version) is not int or version != 1:
        raise ValueError("the allow list version must be 1")
    items = data["devices"]
    if not isinstance(items, list):
        raise ValueError("devices must be an array")
    devices: list[Device] = []
    seen: set[str] = set()
    for item in items:
        device = _parse_device(item)
        if device.stable_id in seen:
            raise ValueError("duplicate stable_id")
        seen.add(device.stable_id)
        devices.append(device)
    return AllowList(tuple(devices))


class AllowListFile:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._key: tuple[int, int, int] | None = None
        self._allow = AllowList()

    def current(self) -> AllowList:
        try:
            st = self._path.stat()
        except OSError, ValueError:
            self._key = None
            self._allow = AllowList()
            return self._allow
        key = (st.st_ino, st.st_size, st.st_mtime_ns)
        if key == self._key:
            return self._allow
        try:
            allow = parse_allow_list(self._path.read_bytes().decode("utf-8"))
        except OSError, ValueError, RecursionError:
            allow = AllowList()
        self._key = key
        self._allow = allow
        return allow


def check_origin(headers: Mapping[str, str], expected: str, *, required: bool) -> None:
    values = [
        value
        for name, value in headers.items()
        if isinstance(name, str) and name.isascii() and name.lower() == "origin"
    ]
    if len(values) > 1:
        raise AuthError("more than one Origin header")
    if not values:
        if required:
            raise AuthError("the Origin header is missing")
        return
    value = values[0]
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not expected.isascii()
        or value.lower() != expected.lower()
    ):
        raise AuthError("the Origin does not match")


def authorize(whois: StableIdSource, allow: AllowList, addr: str) -> Device:
    device = allow.find(whois.stable_id(addr))
    if device is None:
        raise AuthError("the device is not on the allow list")
    return device


def recheck[K](connections: Mapping[K, str], allow: AllowList) -> list[K]:
    return [key for key, stable in connections.items() if allow.find(stable) is None]
