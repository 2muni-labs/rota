"""Shared workspace state: per-target canvases, layout changes and state events.

Technical design 4.15 ("상태 모델", "접속과 상태 이벤트"). Pure state and its
file; m-ws-wire connects it to the server.
"""

import json
import os
import re
import tempfile
import time
from collections import deque
from collections.abc import Callable
from copy import deepcopy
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

# Limits and patterns of schemas/workspace/protocol.v1.json.
_MAX_CHANGES: Final = 64
_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_REQUEST_ID: Final = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_KIND: Final = re.compile(r"[a-z][a-z_]{0,31}")
# The form of the panel ids this module issues.
_PANEL_ID: Final = re.compile(r"p-([1-9][0-9]*)")
# How many applied add requests are remembered per connection generation.
_REMEMBERED: Final = 64


class SaveError(Exception):
    """The state file could not be written; nothing was applied."""


class Workspace:
    """Canvases of every target, the state event stream and the input lock."""

    stream_gen: int
    seq: int
    input_locked: bool
    preserved: Path | None

    def __init__(
        self,
        path: Path,
        *,
        stream_gen: int,
        next_panel: int,
        canvases: dict[str, dict],
        preserved: Path | None,
        keep_events: int,
    ) -> None:
        self.stream_gen = stream_gen
        self.seq = 0
        self.input_locked = False
        self.preserved = preserved
        self._path = path
        self._next_panel = next_panel
        self._canvases = canvases
        self._events: deque[dict] = deque(maxlen=keep_events)
        # conn_gen -> request_id -> reply, for applied messages with an add.
        self._replies: dict[int, dict[str, dict]] = {}

    @classmethod
    def load(
        cls,
        path: Path,
        *,
        keep_events: int = EVENT_KEEP,
        now: Callable[[], float] = time.time,
    ) -> Workspace:
        """Read the state file and start a new event stream.

        A file of another format is renamed aside, never overwritten.
        """
        previous_gen, next_panel, canvases = 0, 1, {}
        preserved = None
        try:
            stored = _parse(path.read_bytes())
        except FileNotFoundError:
            pass
        except OSError, ValueError, RecursionError:
            preserved = _set_aside(path)
        else:
            previous_gen, next_panel, canvases = stored
        workspace = cls(
            path,
            stream_gen=max(previous_gen + 1, int(now())),
            next_panel=next_panel,
            canvases=canvases,
            preserved=preserved,
            keep_events=keep_events,
        )
        workspace._save(canvases, next_panel)
        return workspace

    def canvas(self, target: str) -> dict:
        found = self._canvases.get(target)
        if found is None:
            return {"version": 0, "panels": {}}
        return deepcopy(found)

    def snapshot(self) -> dict:
        return {
            "type": "snapshot",
            "stream_gen": self.stream_gen,
            "seq": self.seq,
            "canvases": {
                target: deepcopy(canvas)
                for target, canvas in self._canvases.items()
                if canvas["panels"] or canvas["version"] > 0
            },
            "input_locked": self.input_locked,
        }

    def resume(self, events: tuple[int, int] | None) -> tuple[dict, list[dict]]:
        """Return welcome.events and the messages that follow the welcome."""
        if events is not None:
            stream_gen, last_seq = events
            missed = self.seq - last_seq
            if (
                stream_gen == self.stream_gen
                and 0 <= last_seq <= self.seq
                and missed <= len(self._events)
            ):
                kept = list(self._events)[len(self._events) - missed :]
                return self._welcome_events("replay", last_seq), deepcopy(kept)
        return self._welcome_events("snapshot", self.seq), [self.snapshot()]

    def apply(
        self, message: dict, *, conn_gen: int, can_write: bool
    ) -> tuple[dict, dict | None]:
        """Apply one layout_change; return its reply and the event to broadcast.

        Raises SaveError, leaving the state as it was, when the file cannot be
        written.
        """
        if not _is_layout_change(message):
            return self._reject_bad_message(message), None
        request_id = message["request_id"]
        target = message["target"]
        changes = message["changes"]
        if not can_write:
            return self._reject(request_id, target, "view_only"), None
        remembered = self._replies.get(conn_gen, {}).get(request_id)
        if remembered is not None:
            return deepcopy(remembered), None

        canvas = self.canvas(target)
        panels = canvas["panels"]
        if _is_invalid(message, canvas):
            return self._reject(request_id, target, "layout_invalid"), None
        conflicts = [
            change["panel_id"]
            for change in changes
            if change["op"] != "add"
            and (
                change["panel_id"] not in panels
                or panels[change["panel_id"]]["rev"] != change["base_rev"]
            )
        ]
        if conflicts:
            reply = self._reject(request_id, target, "layout_conflict")
            reply["conflicts"] = conflicts
            return reply, None

        next_panel = self._next_panel
        added: list[str] = []
        changed: dict[str, dict | None] = {}
        for change in changes:
            if change["op"] == "add":
                panel_id = f"p-{next_panel}"
                next_panel += 1
                added.append(panel_id)
                panels[panel_id] = _new_panel(change, _top_z(panels.values()))
            else:
                panel_id = change["panel_id"]
                _change_panel(panels, change)
            changed[panel_id] = panels.get(panel_id)
        canvas["version"] += 1

        canvases = {**self._canvases, target: canvas}
        self._save(canvases, next_panel)
        self._canvases = canvases
        self._next_panel = next_panel

        event = self._record(
            {
                "kind": "layout",
                "target": target,
                "version": canvas["version"],
                "request_id": request_id,
                "panels": changed,
            }
        )
        reply = {
            "type": "layout_result",
            "request_id": request_id,
            "result": "applied",
            "version": canvas["version"],
        }
        if added:
            reply["added"] = added
            self._remember(conn_gen, request_id, reply)
        return reply, event

    def set_input_lock(self, locked: bool) -> dict | None:
        """Take the lock value; return the event when it changed."""
        if locked == self.input_locked:
            return None
        self.input_locked = locked
        return self._record({"kind": "input_lock", "input_locked": locked})

    def record_terminals(self, target: str, terminals: list[dict]) -> dict:
        """Number and keep a terminals event for one target; return a copy."""
        return self._record(
            {"kind": "terminals", "target": target, "terminals": terminals}
        )

    def _welcome_events(self, mode: str, from_seq: int) -> dict:
        return {"stream_gen": self.stream_gen, "mode": mode, "from_seq": from_seq}

    def _record(self, fields: dict) -> dict:
        """Number and keep one event; return a copy of it."""
        self.seq += 1
        event = {
            "type": "event",
            "stream_gen": self.stream_gen,
            "seq": self.seq,
            **fields,
        }
        self._events.append(deepcopy(event))
        return deepcopy(event)

    def _remember(self, conn_gen: int, request_id: str, reply: dict) -> None:
        replies = self._replies.setdefault(conn_gen, {})
        replies[request_id] = deepcopy(reply)
        if len(replies) > _REMEMBERED:
            del replies[next(iter(replies))]

    def _reject(self, request_id: str, target: str | None, code: str) -> dict:
        current = (
            {"version": 0, "panels": {}} if target is None else self.canvas(target)
        )
        return {
            "type": "layout_result",
            "request_id": request_id,
            "result": "rejected",
            "code": code,
            "current": current,
        }

    def _reject_bad_message(self, message: object) -> dict:
        fields = message if isinstance(message, dict) else {}
        request_id = fields.get("request_id")
        target = fields.get("target")
        return self._reject(
            request_id if _matches(_REQUEST_ID, request_id) else "-",
            target if _matches(_ID, target) else None,
            "bad_message",
        )

    def _save(self, canvases: dict[str, dict], next_panel: int) -> None:
        """Replace the state file atomically with mode 0600."""
        text = json.dumps(
            {
                "format": FORMAT,
                "stream_gen": self.stream_gen,
                "next_panel": next_panel,
                "canvases": canvases,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        temporary = None
        try:
            descriptor, temporary = tempfile.mkstemp(
                dir=self._path.parent, prefix=f".{self._path.name}.", suffix=".tmp"
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                os.fchmod(file.fileno(), 0o600)
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self._path)
        except OSError as error:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
            raise SaveError(f"cannot write {self._path}: {error}") from error


# --- the contract -----------------------------------------------------------


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _is_integer(value: object, minimum: int) -> bool:
    """JSON Schema "integer": 1.0 counts, true does not."""
    if isinstance(value, float):
        return value.is_integer() and value >= minimum
    return type(value) is int and value >= minimum


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_coord(value: object) -> bool:
    return _is_number(value) and -1_000_000 <= value <= 1_000_000


def _is_extent(value: object) -> bool:
    return _is_number(value) and 0 < value <= 100_000


def _is_ref(value: object) -> bool:
    if not isinstance(value, dict) or "target" not in value:
        return False
    return all(
        _is_integer(item, 1)
        if key == "run"
        else key in ("target", "task", "instance") and _matches(_ID, item)
        for key, item in value.items()
    )


_FIELDS: Final[dict[str, Callable[[object], bool]]] = {
    "kind": lambda value: _matches(_KIND, value),
    "ref": _is_ref,
    "x": _is_coord,
    "y": _is_coord,
    "w": _is_extent,
    "h": _is_extent,
    "panel_id": lambda value: _matches(_ID, value),
    "base_rev": lambda value: _is_integer(value, 1),
}
# op -> (required fields, optional fields), besides op itself.
_CHANGES: Final = {
    "add": (("kind", "ref", "x", "y", "w", "h"), ()),
    "move": (("panel_id", "base_rev", "x", "y"), ()),
    "resize": (("panel_id", "base_rev", "w", "h"), ("x", "y")),
    "raise": (("panel_id", "base_rev"), ()),
    "remove": (("panel_id", "base_rev"), ()),
}


def _is_change(change: object) -> bool:
    if not isinstance(change, dict):
        return False
    name = change.get("op")
    if not isinstance(name, str) or name not in _CHANGES:
        return False
    required, optional = _CHANGES[name]
    fields = change.keys() - {"op"}
    return set(required) <= fields <= {*required, *optional} and all(
        _FIELDS[field](change[field]) for field in fields
    )


def _is_layout_change(message: object) -> bool:
    if not isinstance(message, dict) or message.keys() != {
        "type",
        "target",
        "base_version",
        "request_id",
        "changes",
    }:
        return False
    changes = message["changes"]
    return (
        message["type"] == "layout_change"
        and _matches(_ID, message["target"])
        and _is_integer(message["base_version"], 0)
        and _matches(_REQUEST_ID, message["request_id"])
        and isinstance(changes, list)
        and 1 <= len(changes) <= _MAX_CHANGES
        and all(_is_change(change) for change in changes)
    )


# --- layout -------------------------------------------------------------------


def _is_invalid(message: dict, canvas: dict) -> bool:
    """Whether a well-formed message asks for something that is never allowed."""
    if message["base_version"] > canvas["version"]:
        return True
    adds = [change for change in message["changes"] if change["op"] == "add"]
    if any(
        change["kind"] not in PANEL_KINDS
        or change["ref"]["target"] != message["target"]
        for change in adds
    ):
        return True
    named = [
        change["panel_id"] for change in message["changes"] if "panel_id" in change
    ]
    if len(named) != len(set(named)):
        return True
    removed = {
        change["panel_id"] for change in message["changes"] if change["op"] == "remove"
    }
    count = len(canvas["panels"]) + len(adds) - len(removed & canvas["panels"].keys())
    return count > MAX_PANELS


def _top_z(panels: object) -> int:
    """The z just above every given panel; 0 when there is none."""
    return max((panel["z"] + 1 for panel in panels), default=0)


def _new_panel(change: dict, z: int) -> dict:
    ref = dict(change["ref"])
    if "run" in ref:
        ref["run"] = int(ref["run"])
    return {
        "kind": change["kind"],
        "ref": ref,
        "x": change["x"],
        "y": change["y"],
        "w": change["w"],
        "h": change["h"],
        "z": z,
        "rev": 1,
    }


def _change_panel(panels: dict[str, dict], change: dict) -> None:
    """Apply one move, resize, raise or remove to the panel it names."""
    panel_id = change["panel_id"]
    if change["op"] == "remove":
        del panels[panel_id]
        return
    panel = panels[panel_id]
    if change["op"] == "raise":
        others = [other for key, other in panels.items() if key != panel_id]
        if others:
            panel["z"] = _top_z(others)
    else:
        for field in ("x", "y", "w", "h"):
            if field in change:
                panel[field] = change[field]
    panel["rev"] += 1


# --- the file -----------------------------------------------------------------


def _parse(content: bytes) -> tuple[int, int, dict[str, dict]]:
    """Return stream_gen, next_panel and canvases; ValueError if unsupported."""
    data = json.loads(content.decode("utf-8"))
    if not isinstance(data, dict) or data.keys() != {
        "format",
        "stream_gen",
        "next_panel",
        "canvases",
    }:
        raise ValueError("not a state file")
    stream_gen, next_panel = data["stream_gen"], data["next_panel"]
    canvases = data["canvases"]
    if not (
        type(data["format"]) is int
        and data["format"] == FORMAT
        and type(stream_gen) is int
        and stream_gen >= 1
        and type(next_panel) is int
        and next_panel >= 1
        and isinstance(canvases, dict)
        and all(
            _matches(_ID, target) and _is_stored_canvas(canvas, next_panel)
            for target, canvas in canvases.items()
        )
    ):
        raise ValueError("unsupported state file")
    return stream_gen, next_panel, canvases


def _is_stored_canvas(canvas: object, next_panel: int) -> bool:
    if not isinstance(canvas, dict) or canvas.keys() != {"version", "panels"}:
        return False
    version, panels = canvas["version"], canvas["panels"]
    if type(version) is not int or version < 0 or not isinstance(panels, dict):
        return False
    for panel_id, panel in panels.items():
        issued = _PANEL_ID.fullmatch(panel_id)
        # An id at or past next_panel would be overwritten by a later add.
        if not (_matches(_ID, panel_id) and issued and int(issued[1]) < next_panel):
            return False
        if not _is_panel(panel):
            return False
    return True


def _is_panel(panel: object) -> bool:
    """The contract's panel, which tolerates fields it does not know."""
    if not isinstance(panel, dict):
        return False
    fields = ("kind", "ref", "x", "y", "w", "h")
    return (
        all(field in panel and _FIELDS[field](panel[field]) for field in fields)
        and _is_integer(panel.get("z"), 0)
        and _is_integer(panel.get("rev"), 1)
    )


def _set_aside(path: Path) -> Path:
    """Rename an unsupported file to a free .unsupported name."""
    aside = path.with_name(f"{path.name}.unsupported")
    number = 0
    while os.path.lexists(aside):
        number += 1
        aside = path.with_name(f"{path.name}.unsupported.{number}")
    try:
        path.rename(aside)
    except OSError as error:
        raise SaveError(f"cannot set {path} aside: {error}") from error
    return aside
