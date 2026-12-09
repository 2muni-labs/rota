"""Device authentication for the workspace server (technical design 4.15).

LocalAPI whois of the peer address, the StableID allow list, the Origin check
and the recheck of open connections. The LocalAPI password grants the whole
LocalAPI, so this module only ever sends GET /localapi/v0/whois, through
http.client: no redirects and no proxy variables.
"""

import http.client
import ipaddress
import time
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
        raise NotImplementedError


class StableIdSource(Protocol):
    def stable_id(self, addr: str) -> str: ...


def read_credentials(tailscale_dir: Path = TAILSCALE_DIR) -> Credentials:
    raise NotImplementedError


class WhoisClient:
    def __init__(
        self,
        credentials: Credentials,
        *,
        connect: Callable[..., http.client.HTTPConnection] = http.client.HTTPConnection,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        raise NotImplementedError

    def stable_id(self, addr: str) -> str:
        raise NotImplementedError


def parse_allow_list(text: str) -> AllowList:
    raise NotImplementedError


class AllowListFile:
    def __init__(self, path: Path) -> None:
        raise NotImplementedError

    def current(self) -> AllowList:
        raise NotImplementedError


def check_origin(headers: Mapping[str, str], expected: str, *, required: bool) -> None:
    raise NotImplementedError


def authorize(whois: StableIdSource, allow: AllowList, addr: str) -> Device:
    raise NotImplementedError


def recheck[K](connections: Mapping[K, str], allow: AllowList) -> list[K]:
    raise NotImplementedError
