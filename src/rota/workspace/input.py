"""Terminal input: permission, the host lock, audit, ownership and seq (m-ws-input).

Security design chapter 4 and technical design 4.15 define the behaviour. One
InstanceInput judges the input of one session instance and is its
terminal.Access. The host input lock is one file; the audit log is one JSON
line per input, never its bytes. Connections, messages and the PTY writer are
wired by m-ws-wire.
"""

import base64
import binascii
import json
import os
import tempfile
import time
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

LOCK_NAME = "input-lock.json"
AUDIT_DIR = "audit"
MAX_INPUT = 65_536
MAX_SIZE = 1000

_PERMISSIONS = ("view", "input")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _utc_now() -> datetime:
    return datetime.now(UTC)


class BadInput(ValueError):
    """A term_input or term_resize message that is not well formed."""


class InputLock:
    """The host input lock: locked while its file exists."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    def locked(self) -> bool:
        try:
            os.stat(self._path)
        except FileNotFoundError:
            return False
        except OSError:
            return True  # fail closed
        return True


def lock(path: Path, *, now_iso: Callable[[], str] = _now_iso) -> None:
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    line = json.dumps({"locked_at": now_iso()}) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        try:
            os.fchmod(fd, 0o600)
            data = line.encode()
            while data:
                written = os.write(fd, data)
                data = data[written:]
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def unlock(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


class AuditLog:
    """One JSON line per input in a daily file; never the input bytes."""

    def __init__(
        self, directory: Path, *, now: Callable[[], datetime] = _utc_now
    ) -> None:
        self._directory = Path(directory)
        self._now = now
        self._failed = False

    @property
    def failed(self) -> bool:
        return self._failed

    def record(self, entry: Mapping[str, object]) -> None:
        if self._failed:
            return
        try:
            moment = self._now().astimezone(UTC)
            line = (
                json.dumps(
                    {"at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"), **entry},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )
            data = line.encode("utf-8")
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = self._directory / f"input-{moment:%Y-%m-%d}.jsonl"
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                written = os.write(fd, data)
            finally:
                os.close(fd)
            if written != len(data):
                self._failed = True
        except Exception:
            self._failed = True


@dataclass(frozen=True)
class Conn:
    """What input needs to know of one connection."""

    key: Hashable
    conn_gen: int
    device_id: str
    device: str
    permission: Literal["view", "input"]


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class InstanceInput:
    """Ownership and input of one session instance; a terminal.Access."""

    def __init__(
        self,
        instance: str,
        window_id: str,
        *,
        lock: InputLock,
        audit: AuditLog,
        write: Callable[[bytes], int],
        resize: Callable[[int, int], None],
    ) -> None:
        self._instance = instance
        self._window_id = window_id
        self._lock = lock
        self._audit = audit
        self._write = write
        self._resize = resize
        self._conns: dict[Hashable, Conn] = {}
        self._owner: Hashable | None = None
        self._has_owner = False
        self._owner_gen = 0
        self._next_seq = 1
        self._ended = False

    @property
    def owner_gen(self) -> int:
        return self._owner_gen

    def _is_owner(self, key: Hashable) -> bool:
        return self._has_owner and self._owner == key

    def _release(self) -> None:
        self._owner = None
        self._has_owner = False

    def attach(self, conn: Conn) -> None:
        if conn.key in self._conns:
            raise ValueError(f"connection already attached: {conn.key!r}")
        self._conns[conn.key] = conn

    def detach(self, key: Hashable) -> bool:
        if key not in self._conns:
            return False
        del self._conns[key]
        if self._is_owner(key):
            self._release()
            return True
        return False

    def set_permission(self, key: Hashable, permission: str) -> bool:
        if permission not in _PERMISSIONS:
            raise ValueError(f"unknown permission: {permission!r}")
        conn = self._conns.get(key)
        if conn is None:
            return False
        self._conns[key] = replace(conn, permission=permission)  # type: ignore[arg-type]
        if permission == "view" and self._is_owner(key):
            self._release()
            return True
        return False

    def end(self) -> None:
        self._ended = True

    def owner(self, key: Hashable) -> dict[str, object]:
        if not self._has_owner:
            return {"owner_gen": self._owner_gen, "holder": "none"}
        if self._owner == key:
            return {"owner_gen": self._owner_gen, "holder": "you"}
        holder = self._conns[self._owner]
        return {
            "owner_gen": self._owner_gen,
            "holder": "other",
            "device": holder.device,
        }

    def input_reason(self, key: Hashable) -> str | None:
        conn = self._conns.get(key)
        if conn is None:
            return "not_owner"
        if conn.permission != "input":
            return "view_only"
        if self._lock.locked() or self._audit.failed:
            return "input_locked"
        if not self._is_owner(key):
            return "not_owner"
        return None

    def take(self, key: Hashable) -> bool:
        conn = self._conns.get(key)
        if (
            conn is None
            or self._ended
            or conn.permission != "input"
            or self._lock.locked()
            or self._audit.failed
            or self._is_owner(key)
        ):
            return False
        self._owner = key
        self._has_owner = True
        self._owner_gen += 1
        self._next_seq = 1
        return True

    def _check(
        self,
        key: Hashable,
        message: Mapping[str, object],
        state: Mapping[str, object],
    ) -> str | None:
        if message["instance"] != self._instance:
            return "instance_mismatch"
        if self._ended:
            return "instance_ended"
        reason = self.input_reason(key)
        if reason is not None:
            return reason
        if message["owner_gen"] != self._owner_gen:
            return "owner_gen_stale"
        if state.get("open") is not True:
            code = state.get("reason")
            return code if isinstance(code, str) else "resyncing"
        seq = message["seq"]
        assert isinstance(seq, int)
        if seq < self._next_seq:
            return "seq_duplicate"
        if seq > self._next_seq:
            return "seq_out_of_order"
        return None

    def _finish(
        self,
        conn: Conn,
        message: Mapping[str, object],
        kind: str,
        size: int,
        result: str,
        code: str | None,
        extra: Mapping[str, object],
    ) -> dict[str, object]:
        reply: dict[str, object] = {
            "type": "input_result",
            "instance": message["instance"],
            "owner_gen": message["owner_gen"],
            "seq": message["seq"],
            "result": result,
        }
        entry: dict[str, object] = {
            "kind": kind,
            "device_id": conn.device_id,
            "device": conn.device,
            "conn_gen": conn.conn_gen,
            "instance": message["instance"],
            "window_id": self._window_id,
            "owner_gen": message["owner_gen"],
            "seq": message["seq"],
            "bytes": size,
            "result": result,
        }
        if code is not None:
            reply["code"] = code
            entry["code"] = code
        entry.update(extra)
        self._audit.record(entry)
        return reply

    def submit_input(
        self,
        key: Hashable,
        message: Mapping[str, object],
        state: Mapping[str, object],
    ) -> dict[str, object]:
        conn = self._conns[key]
        if not isinstance(message.get("instance"), str):
            raise BadInput("instance must be a string")
        if not _is_int(message.get("owner_gen")) or not _is_int(message.get("seq")):
            raise BadInput("owner_gen and seq must be integers")
        encoded = message.get("data")
        if not isinstance(encoded, str):
            raise BadInput("data must be a string")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise BadInput("data is not base64") from exc
        if not 1 <= len(data) <= MAX_INPUT:
            raise BadInput("data length out of range")

        code = self._check(key, message, state)
        if code is not None:
            return self._finish(conn, message, "input", len(data), "rejected", code, {})
        self._next_seq += 1
        result = "applied"
        remaining = memoryview(data)
        while remaining:
            try:
                written = self._write(bytes(remaining))
            except Exception:
                result = "unknown"
                break
            if not isinstance(written, int) or written <= 0:
                result = "unknown"
                break
            remaining = remaining[written:]
        return self._finish(conn, message, "input", len(data), result, None, {})

    def submit_resize(
        self,
        key: Hashable,
        message: Mapping[str, object],
        state: Mapping[str, object],
    ) -> dict[str, object]:
        conn = self._conns[key]
        if not isinstance(message.get("instance"), str):
            raise BadInput("instance must be a string")
        for name in ("owner_gen", "seq", "cols", "rows"):
            if not _is_int(message.get(name)):
                raise BadInput(f"{name} must be an integer")
        cols = message["cols"]
        rows = message["rows"]
        assert isinstance(cols, int) and isinstance(rows, int)
        extra = {"cols": cols, "rows": rows}

        code = self._check(key, message, state)
        if code is not None:
            return self._finish(conn, message, "resize", 0, "rejected", code, extra)
        self._next_seq += 1
        if not (1 <= cols <= MAX_SIZE and 1 <= rows <= MAX_SIZE):
            return self._finish(
                conn, message, "resize", 0, "rejected", "resize_out_of_range", extra
            )
        try:
            self._resize(cols, rows)
        except Exception:
            result = "unknown"
        else:
            result = "applied"
        return self._finish(conn, message, "resize", 0, result, None, extra)


__all__ = [
    "AUDIT_DIR",
    "LOCK_NAME",
    "MAX_INPUT",
    "MAX_SIZE",
    "AuditLog",
    "BadInput",
    "Conn",
    "InputLock",
    "InstanceInput",
    "lock",
    "unlock",
]
