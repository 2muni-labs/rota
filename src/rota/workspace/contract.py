"""Receive the contract relay's subscription in the workspace server (ADR 0057)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

PROTOCOL: Final = 1
KNOWN: Final = {
    "status": 1,
    "show": 1,
    "events": 2,
    "doctor_checks": 1,
    "roadmap": 1,
    "versions": 2,
}
MAX_LINE: Final = 1 << 20
EVENT_KEEP: Final = 256
PING_EVERY: Final = 10.0
SILENCE_LIMIT: Final = 30.0
BACKOFF_FIRST: Final = 1.0
BACKOFF_MAX: Final = 10.0


class RelayProtocolError(Exception):
    """The relay sent something this server cannot follow."""


@dataclass(frozen=True, slots=True)
class Change:
    """One visible change: a contract item, new events or the connection."""

    kind: str
    key: str | None
    data: object


def _now() -> str:
    return datetime.now(UTC).isoformat()


class ContractView:
    """The latest contract data, which kinds are disabled, and staleness."""

    def __init__(self, *, event_keep: int = EVENT_KEEP) -> None:
        raise NotImplementedError

    def hello(self, message: Mapping[str, object]) -> dict[str, object]:
        raise NotImplementedError

    def receive(self, message: Mapping[str, object]) -> list[Change]:
        raise NotImplementedError

    def disconnected(self, at: str) -> list[Change]:
        raise NotImplementedError

    def state(self) -> dict[str, object]:
        raise NotImplementedError


async def follow(
    path: Path,
    view: ContractView,
    on_change: Callable[[list[Change]], None],
    *,
    stop: asyncio.Event,
    now: Callable[[], str] = _now,
    ping_every: float = PING_EVERY,
    silence_limit: float = SILENCE_LIMIT,
    backoff_first: float = BACKOFF_FIRST,
    backoff_max: float = BACKOFF_MAX,
) -> None:
    """Follow the relay until stop is set, reconnecting with backoff."""
    raise NotImplementedError
