"""Shared workspace state: per-target canvases, layout changes and state events.

Technical design 4.15 ("상태 모델", "접속과 상태 이벤트"). Pure state and its
file; m-ws-wire connects it to the server.
"""

import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

FORMAT: Final = 1
STATE_FILE: Final = "state.v1.json"
PANEL_KINDS: Final = (
    "terminal",
    "board",
    "log",
    "task",
    "diff",
    "process",
    "merge",
    "ops",
    "agents",
    "progress",
)
EVENT_KEEP: Final = 1024
MAX_PANELS: Final = 256


class SaveError(Exception):
    """The state file could not be written; nothing was applied."""


class Workspace:
    """Canvases of every target, the state event stream and the input lock."""

    stream_gen: int
    seq: int
    input_locked: bool
    preserved: Path | None

    @classmethod
    def load(
        cls,
        path: Path,
        *,
        keep_events: int = EVENT_KEEP,
        now: Callable[[], float] = time.time,
    ) -> Workspace:
        raise NotImplementedError

    def canvas(self, target: str) -> dict:
        raise NotImplementedError

    def snapshot(self) -> dict:
        raise NotImplementedError

    def resume(self, events: tuple[int, int] | None) -> tuple[dict, list[dict]]:
        raise NotImplementedError

    def apply(
        self, message: dict, *, conn_gen: int, can_write: bool
    ) -> tuple[dict, dict | None]:
        raise NotImplementedError

    def set_input_lock(self, locked: bool) -> dict | None:
        raise NotImplementedError
