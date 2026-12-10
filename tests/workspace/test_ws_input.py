"""Workspace terminal input: permission, lock, audit, ownership, seq (m-ws-input).

Security design chapter 4 and technical design 4.15 define the behaviour; the
messages follow schemas/workspace/protocol.v1.json.
"""

import base64
import json
import os
import stat
from collections.abc import Hashable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rota.workspace import input as winput
from rota.workspace.input import (
    AUDIT_DIR,
    LOCK_NAME,
    MAX_INPUT,
    MAX_SIZE,
    AuditLog,
    BadInput,
    Conn,
    InputLock,
    InstanceInput,
    lock,
    unlock,
)
from rota.workspace.terminal import Access, Session
from test_protocol import validator

INSTANCE = "i-4242-3-7-5150"
WINDOW = "@3"
SERVER = validator("server")
OPEN = {"open": True}
NOW = datetime(2026, 12, 10, 9, 30, 15, tzinfo=UTC)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def term_input(
    data: bytes = b"ls\r",
    *,
    seq: int = 1,
    owner_gen: int = 1,
    instance: str = INSTANCE,
) -> dict[str, object]:
    return {
        "type": "term_input",
        "instance": instance,
        "owner_gen": owner_gen,
        "seq": seq,
        "data": b64(data),
    }


def term_resize(
    cols: int = 100,
    rows: int = 30,
    *,
    seq: int = 1,
    owner_gen: int = 1,
    instance: str = INSTANCE,
) -> dict[str, object]:
    return {
        "type": "term_resize",
        "instance": instance,
        "owner_gen": owner_gen,
        "seq": seq,
        "cols": cols,
        "rows": rows,
    }


def conn(
    key: Hashable = "a",
    *,
    conn_gen: int = 1,
    device: str = "iPad",
    permission: str = "input",
) -> Conn:
    return Conn(key, conn_gen, f"n{device}", device, permission)  # type: ignore[arg-type]


@dataclass
class World:
    root: Path
    writes: list[bytes] = field(default_factory=list)
    write_plan: list[int | Exception] | None = None
    resizes: list[tuple[int, int]] = field(default_factory=list)
    resize_error: Exception | None = None
    now: datetime = NOW

    @property
    def lock_path(self) -> Path:
        return self.root / LOCK_NAME

    @property
    def audit_dir(self) -> Path:
        return self.root / AUDIT_DIR

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        if self.write_plan is None:
            return len(data)
        step = self.write_plan.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def resize(self, cols: int, rows: int) -> None:
        self.resizes.append((cols, rows))
        if self.resize_error is not None:
            raise self.resize_error

    def make(self) -> InstanceInput:
        return InstanceInput(
            INSTANCE,
            WINDOW,
            lock=InputLock(self.lock_path),
            audit=AuditLog(self.audit_dir, now=lambda: self.now),
            write=self.write,
            resize=self.resize,
        )

    def audit(self) -> list[dict[str, object]]:
        path = self.audit_dir / "input-2026-12-10.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "workspace")


def owned(world: World, key: Hashable = "a", **kwargs: object) -> InstanceInput:
    access = world.make()
    access.attach(conn(key, **kwargs))  # type: ignore[arg-type]
    assert access.take(key) is True
    return access


def rejected(code: str, **message: object) -> dict[str, object]:
    base = {"type": "input_result", "instance": INSTANCE, "owner_gen": 1, "seq": 1}
    base.update(message)
    return {**base, "result": "rejected", "code": code}


def applied(result: str = "applied", **message: object) -> dict[str, object]:
    base = {"type": "input_result", "instance": INSTANCE, "owner_gen": 1, "seq": 1}
    base.update(message)
    return {**base, "result": result}


# --- the host input lock -------------------------------------------------------


def test_no_lock_file_means_unlocked(world: World) -> None:
    assert InputLock(world.lock_path).locked() is False


def test_lock_writes_the_file_atomically_and_privately(world: World) -> None:
    lock(world.lock_path, now_iso=lambda: "2026-12-10T09:00:00Z")
    assert InputLock(world.lock_path).locked() is True
    assert json.loads(world.lock_path.read_text()) == {
        "locked_at": "2026-12-10T09:00:00Z"
    }
    assert stat.S_IMODE(world.lock_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(world.root.stat().st_mode) == 0o700
    assert sorted(p.name for p in world.root.iterdir()) == [LOCK_NAME]


def test_lock_twice_keeps_one_file(world: World) -> None:
    lock(world.lock_path, now_iso=lambda: "2026-12-10T09:00:00Z")
    lock(world.lock_path, now_iso=lambda: "2026-12-10T10:00:00Z")
    assert json.loads(world.lock_path.read_text())["locked_at"] == (
        "2026-12-10T10:00:00Z"
    )
    assert sorted(p.name for p in world.root.iterdir()) == [LOCK_NAME]


def test_unlock_removes_the_file_and_is_idempotent(world: World) -> None:
    lock(world.lock_path)
    unlock(world.lock_path)
    assert InputLock(world.lock_path).locked() is False
    unlock(world.lock_path)
    assert InputLock(world.lock_path).locked() is False


def test_the_lock_is_read_on_every_call(world: World) -> None:
    current = InputLock(world.lock_path)
    assert current.locked() is False
    lock(world.lock_path)
    assert current.locked() is True
    unlock(world.lock_path)
    assert current.locked() is False


def test_a_lock_file_that_cannot_be_checked_counts_as_locked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_stat = os.stat

    def denied(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if Path(path) == world.lock_path:  # type: ignore[arg-type]
            raise PermissionError(13, "Permission denied")
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(winput.os, "stat", denied)
    assert InputLock(world.lock_path).locked() is True


def test_the_lock_survives_a_new_reader(world: World) -> None:
    lock(world.lock_path)
    assert InputLock(world.lock_path).locked() is True  # as after a restart


# --- the audit log ---------------------------------------------------------------


def test_the_audit_log_appends_one_line_per_record_with_the_time(
    world: World,
) -> None:
    log = AuditLog(world.audit_dir, now=lambda: NOW)
    log.record({"kind": "input", "bytes": 3})
    log.record({"kind": "resize", "bytes": 0, "device": "아이패드"})
    path = world.audit_dir / "input-2026-12-10.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [
        {"at": "2026-12-10T09:30:15Z", "kind": "input", "bytes": 3},
        {
            "at": "2026-12-10T09:30:15Z",
            "kind": "resize",
            "bytes": 0,
            "device": "아이패드",
        },
    ]
    assert lines[0] == '{"at":"2026-12-10T09:30:15Z","kind":"input","bytes":3}'
    assert "아이패드" in lines[1]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(world.audit_dir.stat().st_mode) == 0o700
    assert log.failed is False


def test_the_audit_log_starts_a_file_per_utc_day(world: World) -> None:
    times = iter(
        [
            datetime(2026, 12, 10, 23, 59, 59, tzinfo=UTC),
            datetime(2026, 12, 11, 0, 0, 1, tzinfo=UTC),
        ]
    )
    log = AuditLog(world.audit_dir, now=lambda: next(times))
    log.record({"n": 1})
    log.record({"n": 2})
    assert sorted(p.name for p in world.audit_dir.iterdir()) == [
        "input-2026-12-10.jsonl",
        "input-2026-12-11.jsonl",
    ]
    second = (world.audit_dir / "input-2026-12-11.jsonl").read_text()
    assert json.loads(second) == {"at": "2026-12-11T00:00:01Z", "n": 2}


def test_a_failed_audit_write_is_remembered_and_never_raises(
    world: World,
) -> None:
    world.root.mkdir(parents=True)
    world.audit_dir.write_text("not a directory")
    log = AuditLog(world.audit_dir, now=lambda: NOW)
    log.record({"n": 1})
    assert log.failed is True
    world.audit_dir.unlink()
    log.record({"n": 2})
    assert log.failed is True
    assert not world.audit_dir.exists()  # nothing written after a failure


def test_any_error_while_auditing_is_a_failure_and_never_raises(
    world: World,
) -> None:
    log = AuditLog(world.audit_dir, now=lambda: NOW)
    log.record({"n": object()})  # not JSON: a TypeError, not an OSError
    assert log.failed is True
    log.record({"n": 2})
    assert not world.audit_dir.exists()


def test_a_partial_audit_write_is_a_failure(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write = os.write

    def short(fd: int, data: bytes) -> int:
        return real_write(fd, data[:5])

    monkeypatch.setattr(winput.os, "write", short)
    log = AuditLog(world.audit_dir, now=lambda: NOW)
    log.record({"n": 1})
    assert log.failed is True


# --- ownership -------------------------------------------------------------------


def test_instance_input_is_a_terminal_access(world: World) -> None:
    access: Access = world.make()
    access.attach(conn("a"))  # type: ignore[attr-defined]
    assert access.owner("a") == {"owner_gen": 0, "holder": "none"}
    assert access.input_reason("a") == "not_owner"


def test_take_makes_the_connection_the_owner_and_bumps_the_generation(
    world: World,
) -> None:
    access = world.make()
    access.attach(conn("a", device="iPad"))
    access.attach(conn("b", conn_gen=2, device="Mac"))
    assert access.owner_gen == 0
    assert access.take("a") is True
    assert access.owner_gen == 1
    assert access.owner("a") == {"owner_gen": 1, "holder": "you"}
    assert access.owner("b") == {"owner_gen": 1, "holder": "other", "device": "iPad"}
    assert access.input_reason("a") is None
    assert access.input_reason("b") == "not_owner"
    assert access.take("b") is True
    assert access.owner_gen == 2
    assert access.owner("a") == {"owner_gen": 2, "holder": "other", "device": "Mac"}
    assert access.input_reason("a") == "not_owner"


def test_taking_again_changes_nothing(world: World) -> None:
    access = owned(world)
    assert access.take("a") is False
    assert access.owner_gen == 1


def test_two_tabs_of_one_device_are_two_owners(world: World) -> None:
    access = world.make()
    access.attach(conn("tab1", conn_gen=1, device="iPad"))
    access.attach(conn("tab2", conn_gen=2, device="iPad"))
    access.take("tab1")
    assert access.input_reason("tab2") == "not_owner"
    assert access.owner("tab2")["holder"] == "other"


@pytest.mark.parametrize("why", ["unknown", "view", "locked", "audit", "ended"])
def test_take_is_refused(world: World, why: str) -> None:
    access = world.make()
    access.attach(conn("a", permission="view" if why == "view" else "input"))
    if why == "locked":
        lock(world.lock_path)
    if why == "audit":
        world.root.mkdir(parents=True)
        world.audit_dir.write_text("x")
        access.submit_input("a", term_input(owner_gen=0), OPEN)  # fails the audit
    if why == "ended":
        access.end()
    key = "zzz" if why == "unknown" else "a"
    assert access.take(key) is False
    assert access.owner_gen == 0
    assert access.owner("a") == {"owner_gen": 0, "holder": "none"}


def test_attaching_a_key_twice_is_an_error(world: World) -> None:
    access = world.make()
    access.attach(conn("a"))
    with pytest.raises(ValueError):
        access.attach(conn("a", conn_gen=9))


def test_detach_releases_ownership_without_a_new_generation(world: World) -> None:
    access = owned(world)
    access.attach(conn("b", conn_gen=2))
    assert access.detach("b") is False
    assert access.detach("a") is True
    assert access.owner_gen == 1
    assert access.detach("a") is False
    assert access.detach("never") is False
    access.attach(conn("c", conn_gen=3))
    assert access.owner("c") == {"owner_gen": 1, "holder": "none"}
    assert access.take("c") is True
    assert access.owner_gen == 2


def test_losing_input_permission_releases_ownership(world: World) -> None:
    access = owned(world)
    access.attach(conn("b", conn_gen=2))
    assert access.set_permission("b", "view") is False
    assert access.set_permission("a", "input") is False
    assert access.set_permission("a", "view") is True
    assert access.owner("a") == {"owner_gen": 1, "holder": "none"}
    assert access.input_reason("a") == "view_only"
    assert access.set_permission("never", "view") is False
    with pytest.raises(ValueError):
        access.set_permission("b", "admin")
    assert access.set_permission("a", "input") is False
    assert access.input_reason("a") == "not_owner"


def test_ending_keeps_the_owner(world: World) -> None:
    access = owned(world)
    access.end()
    assert access.owner("a") == {"owner_gen": 1, "holder": "you"}


def test_input_reasons_come_in_order(world: World) -> None:
    access = world.make()
    assert access.input_reason("nobody") == "not_owner"
    access.attach(conn("v", permission="view"))
    lock(world.lock_path)
    assert access.input_reason("v") == "view_only"
    access.attach(conn("a", conn_gen=2))
    assert access.input_reason("a") == "input_locked"
    unlock(world.lock_path)
    assert access.input_reason("a") == "not_owner"
    access.take("a")
    assert access.input_reason("a") is None
    lock(world.lock_path)
    assert access.input_reason("a") == "input_locked"


def test_the_session_reports_ownership_through_the_access(world: World) -> None:
    access = world.make()
    access.attach(conn("a"))
    access.attach(conn("b", conn_gen=2, device="Mac"))
    access.take("a")
    session = Session(INSTANCE, cols=80, rows=24, access=access)
    sends = session.open("b", "p-1", None)
    [opened] = [s.item for s in sends if isinstance(s.item, dict)]
    assert opened["owner"] == {"owner_gen": 1, "holder": "other", "device": "iPad"}
    assert opened["input"] == {"open": False, "reason": "not_owner"}
    SERVER.validate(opened)


# --- term_input ------------------------------------------------------------------


def test_an_owner_input_is_written_and_applied(world: World) -> None:
    access = owned(world)
    result = access.submit_input("a", term_input(b"ls -la\r"), OPEN)
    assert result == applied()
    SERVER.validate(result)
    assert world.writes == [b"ls -la\r"]
    assert world.audit() == [
        {
            "at": "2026-12-10T09:30:15Z",
            "kind": "input",
            "device_id": "niPad",
            "device": "iPad",
            "conn_gen": 1,
            "instance": INSTANCE,
            "window_id": WINDOW,
            "owner_gen": 1,
            "seq": 1,
            "bytes": 7,
            "result": "applied",
        }
    ]


def test_the_audit_never_holds_the_input_bytes(world: World) -> None:
    access = owned(world)
    secret = b"hunter2-secret-token\r"
    access.submit_input("a", term_input(secret), OPEN)
    access.submit_input("a", term_input(secret, seq=5), OPEN)
    text = (world.audit_dir / "input-2026-12-10.jsonl").read_text()
    assert "hunter2" not in text
    assert b64(secret) not in text


def test_seq_runs_one_by_one(world: World) -> None:
    access = owned(world)
    for seq in (1, 2, 3):
        assert access.submit_input("a", term_input(seq=seq), OPEN)["result"] == (
            "applied"
        )
    assert len(world.writes) == 3


def test_a_seen_seq_is_never_written_twice(world: World) -> None:
    access = owned(world)
    access.submit_input("a", term_input(b"rm x\r", seq=1), OPEN)
    access.submit_input("a", term_input(b"y\r", seq=2), OPEN)
    for seq in (1, 2):
        result = access.submit_input("a", term_input(b"rm x\r", seq=seq), OPEN)
        assert result == rejected("seq_duplicate", seq=seq)
        SERVER.validate(result)
    assert world.writes == [b"rm x\r", b"y\r"]


@pytest.mark.parametrize("seq", [2, 3, 100])
def test_a_skipped_seq_is_refused_and_not_consumed(world: World, seq: int) -> None:
    access = owned(world)
    assert access.submit_input("a", term_input(seq=seq), OPEN) == rejected(
        "seq_out_of_order", seq=seq
    )
    assert world.writes == []
    assert access.submit_input("a", term_input(seq=1), OPEN)["result"] == "applied"


def test_a_rejected_input_does_not_consume_its_seq(world: World) -> None:
    access = owned(world)
    lock(world.lock_path)
    assert access.submit_input("a", term_input(seq=1), OPEN) == rejected("input_locked")
    unlock(world.lock_path)
    assert access.submit_input("a", term_input(seq=1), OPEN) == applied()


def test_a_new_owner_starts_its_seq_again(world: World) -> None:
    access = owned(world)
    access.submit_input("a", term_input(seq=1), OPEN)
    access.submit_input("a", term_input(seq=2), OPEN)
    access.attach(conn("b", conn_gen=2, device="Mac"))
    access.take("b")
    assert access.submit_input("b", term_input(seq=1, owner_gen=2), OPEN) == applied(
        owner_gen=2
    )
    access.take("a")
    assert access.submit_input("a", term_input(seq=3, owner_gen=3), OPEN) == (
        rejected("seq_out_of_order", seq=3, owner_gen=3)
    )
    assert access.submit_input("a", term_input(seq=1, owner_gen=3), OPEN) == applied(
        owner_gen=3
    )


def test_late_input_of_the_old_owner_is_refused(world: World) -> None:
    access = owned(world)
    access.attach(conn("b", conn_gen=2, device="Mac"))
    access.take("b")
    assert access.submit_input("a", term_input(seq=1, owner_gen=1), OPEN) == (
        rejected("not_owner")
    )
    assert world.writes == []


def test_an_input_from_an_older_ownership_of_the_same_connection_is_stale(
    world: World,
) -> None:
    access = owned(world)
    access.attach(conn("b", conn_gen=2))
    access.take("b")
    access.take("a")  # owner_gen 3
    assert access.submit_input("a", term_input(seq=1, owner_gen=1), OPEN) == (
        rejected("owner_gen_stale")
    )
    assert world.writes == []


@pytest.mark.parametrize(
    "setup, message, state, code",
    [
        ("none", term_input(instance="i-1-1-1-1"), OPEN, "instance_mismatch"),
        ("ended", term_input(), OPEN, "instance_ended"),
        ("view", term_input(), OPEN, "view_only"),
        ("locked", term_input(), OPEN, "input_locked"),
        ("other", term_input(), OPEN, "not_owner"),
        ("none", term_input(owner_gen=2), OPEN, "owner_gen_stale"),
        ("none", term_input(), {"open": False, "reason": "resyncing"}, "resyncing"),
        (
            "none",
            term_input(),
            {"open": False, "reason": "unsupported_terminal_state"},
            "unsupported_terminal_state",
        ),
        ("none", term_input(), {"open": False}, "resyncing"),
        ("none", term_input(), {}, "resyncing"),
        ("none", term_input(seq=2), OPEN, "seq_out_of_order"),
    ],
    ids=[
        "instance",
        "ended",
        "view",
        "locked",
        "not-owner",
        "stale",
        "resyncing",
        "unsupported",
        "closed-without-reason",
        "no-state",
        "out-of-order",
    ],
)
def test_each_check_refuses_without_writing(
    world: World,
    setup: str,
    message: dict[str, object],
    state: dict[str, object],
    code: str,
) -> None:
    access = owned(world)
    if setup == "ended":
        access.end()
    if setup == "view":
        access.set_permission("a", "view")
    if setup == "locked":
        lock(world.lock_path)
    if setup == "other":
        access.attach(conn("b", conn_gen=2))
        access.take("b")
        message = {**message, "owner_gen": 2}
    result = access.submit_input("a", message, state)
    expected = rejected(
        code,
        instance=message["instance"],
        owner_gen=message["owner_gen"],
        seq=message["seq"],
    )
    assert result == expected
    SERVER.validate(result)
    assert world.writes == []
    [entry] = world.audit()
    assert entry["result"] == "rejected" and entry["code"] == code
    assert entry["instance"] == message["instance"]


def test_checks_come_in_order(world: World) -> None:
    access = owned(world)
    access.end()
    lock(world.lock_path)
    bad = term_input(instance="i-9-9-9-9", owner_gen=7, seq=9)
    closed = {"open": False, "reason": "resyncing"}
    assert access.submit_input("a", bad, closed)["code"] == "instance_mismatch"
    assert access.submit_input("a", term_input(owner_gen=7, seq=9), closed)["code"] == (
        "instance_ended"
    )
    unlock(world.lock_path)
    fresh = owned(world, "b")
    lock(world.lock_path)
    assert fresh.submit_input("b", term_input(owner_gen=7, seq=9), closed)["code"] == (
        "input_locked"
    )
    unlock(world.lock_path)
    assert fresh.submit_input("b", term_input(owner_gen=7, seq=9), closed)["code"] == (
        "owner_gen_stale"
    )
    assert fresh.submit_input("b", term_input(seq=9), closed)["code"] == "resyncing"
    assert fresh.submit_input("b", term_input(seq=9), OPEN)["code"] == (
        "seq_out_of_order"
    )


def test_a_failed_audit_locks_all_later_input(world: World) -> None:
    access = owned(world)
    world.audit_dir.parent.mkdir(parents=True, exist_ok=True)
    world.audit_dir.write_text("not a directory")
    assert access.submit_input("a", term_input(seq=1), OPEN) == applied()
    assert access.input_reason("a") == "input_locked"
    assert access.submit_input("a", term_input(seq=2), OPEN) == rejected(
        "input_locked", seq=2
    )
    assert world.writes == [b"ls\r"]


def test_a_partial_write_continues_until_every_byte_is_written(world: World) -> None:
    world.write_plan = [2, 3, 1]
    access = owned(world)
    assert access.submit_input("a", term_input(b"abcdef"), OPEN) == applied()
    assert world.writes == [b"abcdef", b"cdef", b"f"]


@pytest.mark.parametrize(
    "plan",
    [
        [OSError(5, "Input/output error")],
        [BlockingIOError()],
        [2, OSError(5, "Input/output error")],
        [0],
        [3, 0],
        [-1],
    ],
    ids=["error", "would-block", "error-after-part", "zero", "zero-after-part", "neg"],
)
def test_a_write_that_cannot_finish_is_unknown_and_never_retried(
    world: World, plan: list[int | Exception]
) -> None:
    world.write_plan = list(plan)
    access = owned(world)
    result = access.submit_input("a", term_input(b"abcdef"), OPEN)
    assert result == applied("unknown")
    SERVER.validate(result)
    assert len(world.writes) == len(plan)
    assert world.audit()[-1]["result"] == "unknown"
    # the seq was consumed: the same seq is a duplicate, never written again
    world.write_plan = None
    assert access.submit_input("a", term_input(b"abcdef"), OPEN) == rejected(
        "seq_duplicate"
    )
    assert len(world.writes) == len(plan)


@pytest.mark.parametrize(
    "change",
    [
        {"data": ""},
        {"data": "!!!!"},
        {"data": "YQ"},
        {"data": "YQ==\n"},
        {"data": b64(b"x" * (MAX_INPUT + 1))},
        {"data": 5},
        {"seq": True},
        {"seq": "1"},
        {"owner_gen": 1.0},
        {"instance": 7},
    ],
    ids=[
        "empty",
        "not-base64",
        "unpadded",
        "newline",
        "too-large",
        "data-int",
        "seq-bool",
        "seq-str",
        "gen-float",
        "instance-int",
    ],
)
def test_a_malformed_input_is_bad_and_leaves_no_trace(
    world: World, change: dict[str, object]
) -> None:
    access = owned(world)
    with pytest.raises(BadInput):
        access.submit_input("a", {**term_input(), **change}, OPEN)
    assert world.writes == []
    assert world.audit() == []
    assert access.submit_input("a", term_input(seq=1), OPEN) == applied()


def test_the_largest_input_is_accepted(world: World) -> None:
    access = owned(world)
    data = bytes(range(256)) * (MAX_INPUT // 256)
    assert len(data) == MAX_INPUT
    assert access.submit_input("a", term_input(data), OPEN) == applied()
    assert world.writes == [data]
    assert world.audit()[-1]["bytes"] == MAX_INPUT


def test_an_unattached_key_is_an_error(world: World) -> None:
    access = world.make()
    with pytest.raises(KeyError):
        access.submit_input("ghost", term_input(), OPEN)
    with pytest.raises(KeyError):
        access.submit_resize("ghost", term_resize(), OPEN)
    assert world.audit() == []


def test_bad_input_is_a_value_error() -> None:
    assert issubclass(BadInput, ValueError)


# --- term_resize -----------------------------------------------------------------


def test_an_owner_resize_is_applied_and_audited(world: World) -> None:
    access = owned(world)
    result = access.submit_resize("a", term_resize(120, 40), OPEN)
    assert result == applied()
    SERVER.validate(result)
    assert world.resizes == [(120, 40)]
    assert world.audit() == [
        {
            "at": "2026-12-10T09:30:15Z",
            "kind": "resize",
            "device_id": "niPad",
            "device": "iPad",
            "conn_gen": 1,
            "instance": INSTANCE,
            "window_id": WINDOW,
            "owner_gen": 1,
            "seq": 1,
            "bytes": 0,
            "result": "applied",
            "cols": 120,
            "rows": 40,
        }
    ]


def test_resize_and_input_share_one_seq_space(world: World) -> None:
    access = owned(world)
    assert access.submit_input("a", term_input(seq=1), OPEN)["result"] == "applied"
    assert access.submit_resize("a", term_resize(seq=2), OPEN)["result"] == "applied"
    assert access.submit_input("a", term_input(seq=2), OPEN) == rejected(
        "seq_duplicate", seq=2
    )
    assert access.submit_resize("a", term_resize(seq=1), OPEN) == rejected(
        "seq_duplicate", seq=1
    )
    assert access.submit_input("a", term_input(seq=3), OPEN)["result"] == "applied"


@pytest.mark.parametrize(
    "cols, rows", [(0, 24), (80, 0), (MAX_SIZE + 1, 24), (80, MAX_SIZE + 1), (65535, 1)]
)
def test_a_resize_out_of_range_is_refused_after_its_seq(
    world: World, cols: int, rows: int
) -> None:
    access = owned(world)
    result = access.submit_resize("a", term_resize(cols, rows), OPEN)
    assert result == rejected("resize_out_of_range")
    assert world.resizes == []
    assert world.audit()[-1]["code"] == "resize_out_of_range"
    assert access.submit_resize("a", term_resize(seq=1), OPEN) == rejected(
        "seq_duplicate"
    )
    assert access.submit_resize("a", term_resize(seq=2), OPEN) == applied(seq=2)


def test_a_resize_takes_both_ends_of_the_range(world: World) -> None:
    access = owned(world)
    assert access.submit_resize("a", term_resize(1, 1, seq=1), OPEN) == applied()
    assert access.submit_resize(
        "a", term_resize(MAX_SIZE, MAX_SIZE, seq=2), OPEN
    ) == applied(seq=2)
    assert world.resizes == [(1, 1), (MAX_SIZE, MAX_SIZE)]


def test_a_failed_resize_is_unknown(world: World) -> None:
    world.resize_error = RuntimeError("tmux failed")
    access = owned(world)
    assert access.submit_resize("a", term_resize(), OPEN) == applied("unknown")
    assert world.audit()[-1]["result"] == "unknown"


@pytest.mark.parametrize(
    "setup, code",
    [
        ("view", "view_only"),
        ("locked", "input_locked"),
        ("ended", "instance_ended"),
        ("other", "not_owner"),
    ],
)
def test_only_the_owner_may_resize(world: World, setup: str, code: str) -> None:
    access = owned(world)
    message = term_resize()
    if setup == "view":
        access.set_permission("a", "view")
    if setup == "locked":
        lock(world.lock_path)
    if setup == "ended":
        access.end()
    if setup == "other":
        access.attach(conn("b", conn_gen=2))
        access.take("b")
        message["owner_gen"] = 2
    result = access.submit_resize("a", message, OPEN)
    assert result["result"] == "rejected" and result["code"] == code
    assert world.resizes == []


def test_a_resize_follows_the_session_state(world: World) -> None:
    access = owned(world)
    state = {"open": False, "reason": "unsupported_terminal_state"}
    assert access.submit_resize("a", term_resize(), state) == rejected(
        "unsupported_terminal_state"
    )
    assert world.resizes == []


@pytest.mark.parametrize(
    "change",
    [{"cols": "80"}, {"rows": True}, {"seq": None}, {"instance": None}],
    ids=["cols-str", "rows-bool", "seq-none", "instance-none"],
)
def test_a_malformed_resize_is_bad(world: World, change: dict[str, object]) -> None:
    access = owned(world)
    with pytest.raises(BadInput):
        access.submit_resize("a", {**term_resize(), **change}, OPEN)
    assert world.resizes == []
    assert world.audit() == []


# --- the module ------------------------------------------------------------------


def test_the_constants() -> None:
    assert (LOCK_NAME, AUDIT_DIR, MAX_INPUT, MAX_SIZE) == (
        "input-lock.json",
        "audit",
        65_536,
        1000,
    )
