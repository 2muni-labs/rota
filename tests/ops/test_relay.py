"""Contract relay core (m-relay-core, ADR 0057, technical design 4.15)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import stat
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema
import pytest

from rota import config, events, relay, roadmap, show, store, versions
from rota.models import CheckLevel, Effort, Grade, Lane, Task, TaskState
from rota.relay import (
    CONTRACTS,
    EVENT_KEEP,
    FILE_POLL,
    GENERATION_FILE,
    KINDS,
    MAX_LINE,
    PROTOCOL,
    QUEUE_LIMIT,
    RING,
    SOCKET_NAME,
    Outbox,
    Relay,
    RelayError,
    RelayServer,
    Watcher,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "schemas" / "relay" / "message.v1.json").read_text())
VALIDATOR = jsonschema.Draft202012Validator(
    SCHEMA, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
)
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
AT = NOW.isoformat()


def valid(message: Mapping[str, object]) -> Mapping[str, object]:
    VALIDATOR.validate(message)
    return message


def roundtrip(value: object) -> object:
    return json.loads(json.dumps(value, ensure_ascii=False))


# --- constants -----------------------------------------------------------------


def test_constants() -> None:
    assert PROTOCOL == 1
    assert KINDS == ("status", "show", "events", "doctor_checks", "roadmap", "versions")
    assert CONTRACTS == {
        "status": 1,
        "show": 1,
        "events": 2,
        "doctor_checks": 1,
        "roadmap": 1,
        "versions": 2,
    }
    assert (MAX_LINE, RING, EVENT_KEEP, QUEUE_LIMIT) == (1 << 20, 256, 256, 64)
    assert (relay.WRITE_TIMEOUT, relay.PING_TIMEOUT) == (10.0, 30.0)
    assert (relay.DB_POLL, FILE_POLL) == (0.2, 5.0)
    assert (SOCKET_NAME, GENERATION_FILE) == ("relay.sock", "generation")


def test_the_contract_versions_match_the_cli_schemas() -> None:
    for kind, version in CONTRACTS.items():
        if kind == "doctor_checks":
            continue
        assert (ROOT / "schemas" / "cli" / f"{kind}.v{version}.json").is_file()


# --- directory and generation --------------------------------------------------


def test_relay_dir(tmp_path: Path) -> None:
    assert relay.relay_dir(tmp_path) == tmp_path / "relay"


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def test_prepare_dir_makes_a_private_directory(tmp_path: Path) -> None:
    directory = tmp_path / "relay"
    assert relay.prepare_dir(directory) == directory / SOCKET_NAME
    assert directory.is_dir() and mode(directory) == 0o700
    assert not (directory / SOCKET_NAME).exists()


def test_prepare_dir_tightens_an_existing_directory(tmp_path: Path) -> None:
    directory = tmp_path / "relay"
    directory.mkdir(mode=0o755)
    os.chmod(directory, 0o755)
    (directory / GENERATION_FILE).write_text("4")
    relay.prepare_dir(directory)
    assert mode(directory) == 0o700
    assert (directory / GENERATION_FILE).read_text() == "4"


def test_prepare_dir_does_not_make_parents(tmp_path: Path) -> None:
    with pytest.raises(RelayError):
        relay.prepare_dir(tmp_path / "missing" / "relay")
    assert not (tmp_path / "missing").exists()


def test_prepare_dir_refuses_a_linked_directory(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "relay").symlink_to(real)
    with pytest.raises(RelayError):
        relay.prepare_dir(tmp_path / "relay")


def test_prepare_dir_refuses_a_file_in_place_of_the_directory(tmp_path: Path) -> None:
    (tmp_path / "relay").write_text("x")
    with pytest.raises(RelayError):
        relay.prepare_dir(tmp_path / "relay")


@pytest.mark.parametrize("kind", ["file", "link", "directory"])
def test_prepare_dir_keeps_what_is_not_a_socket(tmp_path: Path, kind: str) -> None:
    directory = tmp_path / "relay"
    directory.mkdir(mode=0o700)
    path = directory / SOCKET_NAME
    if kind == "file":
        path.write_text("keep")
    elif kind == "link":
        path.symlink_to(tmp_path / "elsewhere")
    else:
        path.mkdir()
    with pytest.raises(RelayError):
        relay.prepare_dir(directory)
    assert path.is_symlink() if kind == "link" else path.exists()


@pytest.mark.parametrize(
    ("stored", "now", "expected"),
    [
        (None, 1_800_000_000.9, 1_800_000_000),
        ("1800000500", 1_800_000_000.0, 1_800_000_501),
        (" 7 \n", 3.0, 8),
        ("seven", 1_800_000_000.0, 1_800_000_000),
        ("-5", 2.0, 2),
        ("", 0.0, 1),
    ],
)
def test_next_generation(
    tmp_path: Path, stored: str | None, now: float, expected: int
) -> None:
    if stored is not None:
        (tmp_path / GENERATION_FILE).write_text(stored)
    assert relay.next_generation(tmp_path, now=lambda: now) == expected
    path = tmp_path / GENERATION_FILE
    assert path.read_text().strip() == str(expected)
    assert mode(path) == 0o600


def test_next_generation_replaces_the_file_from_the_same_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.replace
    sources: list[Path] = []

    def spy(src: object, dst: object) -> None:
        sources.append(Path(str(src)))
        real(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", spy)
    first = relay.next_generation(tmp_path, now=lambda: 10.0)
    second = relay.next_generation(tmp_path, now=lambda: 10.0)
    assert (first, second) == (10, 11)
    assert [src.parent for src in sources] == [tmp_path, tmp_path]
    assert sorted(p.name for p in tmp_path.iterdir()) == [GENERATION_FILE]


# --- database ------------------------------------------------------------------


def make_task(task_id: str, state: TaskState, target: str = "rota") -> Task:
    return Task(
        id=task_id,
        target=target,
        title=f"title {task_id}",
        grade=Grade.L2,
        lane=Lane.C,
        model="sonnet",
        effort=Effort.MEDIUM,
        state=state,
        timeout_sec=300,
        created_at="2026-12-01T00:00:00+00:00",
        updated_at="2026-12-01T00:00:00+00:00",
    )


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Path]]:
    path = tmp_path / "state.db"
    writer = store.connect(path)
    try:
        yield writer, path
    finally:
        writer.close()


@pytest.fixture
def writer(db: tuple[sqlite3.Connection, Path]) -> sqlite3.Connection:
    return db[0]


@pytest.fixture
def reader(db: tuple[sqlite3.Connection, Path]) -> Iterator[sqlite3.Connection]:
    conn = relay.open_readonly(db[1])
    try:
        yield conn
    finally:
        conn.close()


def test_open_readonly_reads_but_never_writes(
    writer: sqlite3.Connection, reader: sqlite3.Connection
) -> None:
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    assert [t.id for t in store.list_tasks(reader)] == ["a"]
    with pytest.raises(sqlite3.OperationalError):
        reader.execute("CREATE TABLE intruder (x)")
    assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_open_readonly_refuses_another_schema(
    db: tuple[sqlite3.Connection, Path],
) -> None:
    writer, path = db
    writer.execute(f"PRAGMA user_version = {len(store.MIGRATIONS) + 1}")
    with pytest.raises(RelayError):
        relay.open_readonly(path)


def test_open_readonly_does_not_migrate(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    sqlite3.connect(path).close()
    with pytest.raises(RelayError):
        relay.open_readonly(path)
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    conn.close()


# --- bodies --------------------------------------------------------------------


def test_wrap_matches_the_cli_envelope() -> None:
    assert relay.wrap("status", {"tasks": []}) == {
        "ok": True,
        "schema_version": 1,
        "tasks": [],
    }
    assert relay.wrap("versions", {"agents": {}})["schema_version"] == 2
    assert relay.wrap("events", {})["schema_version"] == 2
    failed = relay.wrap("roadmap", {"ok": False, "error": "no_ref", "message": "m"})
    assert failed == {
        "ok": False,
        "schema_version": 1,
        "error": "no_ref",
        "message": "m",
    }
    with pytest.raises(KeyError):
        relay.wrap("doctor", {})


def test_status_body(writer: sqlite3.Connection, reader: sqlite3.Connection) -> None:
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    store.insert_task(writer, make_task("b", TaskState.PREPARED, target="other"))
    store.add_pause(writer, "agent_unverified", since=AT, note="n")
    body = relay.status_body(reader, now=NOW)
    assert set(body) == {"tasks", "blocked_chains", "paused", "doctor"}
    assert [row["id"] for row in body["tasks"]] == ["a", "b"]  # type: ignore[index]
    assert body["paused"] == [{"reason": "agent_unverified", "since": AT, "note": "n"}]
    assert body["doctor"] == {"last_at": None, "stale": True}


def test_doctor_checks_body(
    writer: sqlite3.Connection, reader: sqlite3.Connection
) -> None:
    store.record_doctor_check(
        writer, target="rota", item="disk", level=CheckLevel.OK, detail=None, at=AT
    )
    later = (NOW + timedelta(minutes=1)).isoformat()
    store.record_doctor_check(
        writer,
        target="rota",
        item="network",
        level=CheckLevel.WARN,
        detail="slow",
        at=later,
    )
    body = relay.doctor_checks_body(reader, now=NOW + timedelta(minutes=2))
    expected_checks = [
        {
            "target": c.target,
            "item": c.item,
            "level": c.level,
            "at": c.at,
            "detail": c.detail,
        }
        for c in store.list_doctor_checks(reader)
    ]
    assert body == {"checks": expected_checks, "last_at": later, "stale": False}
    assert {c["item"] for c in body["checks"]} == {"disk", "network"}  # type: ignore[union-attr]
    VALIDATOR.validate(
        {
            "type": "update",
            "seq": 1,
            "kind": "doctor_checks",
            "data": relay.wrap("doctor_checks", body),
            "source_at": AT,
        }
    )
    jsonschema.validate(
        relay.wrap("doctor_checks", body),
        {**SCHEMA["$defs"]["doctor_checks"], "$defs": SCHEMA["$defs"]},
    )


# --- Relay ---------------------------------------------------------------------


STATUS = {"ok": True, "schema_version": 1, "tasks": []}


def show_data(name: str) -> dict[str, object]:
    return {"ok": True, "schema_version": 1, "id": name}


def test_put_numbers_changes_and_ignores_repeats() -> None:
    r = Relay(7)
    assert (r.generation, r.seq) == (7, 0)
    first = r.put("status", None, STATUS, source_at=AT)
    assert first == {
        "type": "update",
        "seq": 1,
        "kind": "status",
        "data": STATUS,
        "source_at": AT,
    }
    valid(first)  # type: ignore[arg-type]
    assert r.put("status", None, dict(STATUS), source_at="later") is None
    assert r.seq == 1
    changed = {**STATUS, "tasks": [{"id": "a"}]}
    second = r.put("status", None, changed, source_at=AT)
    assert second is not None and second["seq"] == 2


def test_put_keys() -> None:
    r = Relay(1)
    message = r.put("show", "rota/a", show_data("a"), source_at=AT)
    assert message is not None and message["key"] == "rota/a"
    valid(message)
    for kind, key in [
        ("show", None),
        ("roadmap", None),
        ("status", "x"),
        ("versions", "x"),
        ("events", None),
        ("doctor", None),
    ]:
        with pytest.raises(ValueError):
            r.put(kind, key, STATUS, source_at=AT)
    assert r.seq == 1


def test_put_none_removes_an_item() -> None:
    r = Relay(1)
    assert r.put("show", "rota/a", None, source_at=AT) is None
    assert r.seq == 0
    r.put("show", "rota/a", show_data("a"), source_at=AT)
    removed = r.put("show", "rota/a", None, source_at=AT)
    assert removed == {
        "type": "update",
        "seq": 2,
        "kind": "show",
        "key": "rota/a",
        "data": None,
        "source_at": AT,
    }
    valid(removed)  # type: ignore[arg-type]
    assert [m for m in r.snapshot(["show"]) if m["type"] == "snapshot"] == []


def rows(first: int, last: int) -> list[dict[str, object]]:
    return [
        {"schema_version": 2, "id": n, "task_id": "a", "to_state": "x"}
        for n in range(first, last + 1)
    ]


def test_add_events() -> None:
    r = Relay(1)
    assert r.add_events([], source_at=AT) is None
    message = r.add_events(rows(1, 3), source_at=AT)
    assert message == {
        "type": "update",
        "seq": 1,
        "kind": "events",
        "data": rows(1, 3),
        "cursor": 3,
        "source_at": AT,
    }
    valid(message)  # type: ignore[arg-type]


def test_snapshot_order_and_contents() -> None:
    r = Relay(3)
    r.put("versions", None, {"ok": True, "schema_version": 2}, source_at="v")
    r.put("roadmap", "zeta", {"ok": True, "schema_version": 1}, source_at="z")
    r.put("roadmap", "alpha", {"ok": True, "schema_version": 1}, source_at="a")
    r.put("show", "rota/b", show_data("b"), source_at="b")
    r.put("show", "rota/a", show_data("a"), source_at="a")
    r.put("status", None, STATUS, source_at="s")
    messages = r.snapshot(KINDS)
    for m in messages:
        valid(m)
    shape = [(m["type"], m.get("kind"), m.get("key")) for m in messages]
    assert shape == [
        ("snapshot", "status", None),
        ("snapshot", "show", "rota/a"),
        ("snapshot", "show", "rota/b"),
        ("snapshot", "events", None),
        ("snapshot", "roadmap", "alpha"),
        ("snapshot", "roadmap", "zeta"),
        ("snapshot", "versions", None),
        ("snapshot_end", None, None),
    ]
    assert all(m["seq"] == 6 for m in messages)
    events_message = messages[3]
    assert (events_message["data"], events_message["cursor"]) == ([], 0)
    assert events_message["source_at"] is None
    assert messages[0]["source_at"] == "s" and messages[0]["data"] == STATUS
    assert "key" not in messages[0]


def test_snapshot_filters_kinds_and_keeps_recent_events() -> None:
    r = Relay(1, event_keep=3)
    r.put("status", None, STATUS, source_at=AT)
    r.add_events(rows(1, 2), source_at="first")
    r.add_events(rows(3, 5), source_at="second")
    messages = r.snapshot(["events"])
    assert [m["type"] for m in messages] == ["snapshot", "snapshot_end"]
    assert messages[0]["data"] == rows(3, 5)
    assert (messages[0]["cursor"], messages[0]["source_at"]) == (5, "second")


def test_returned_messages_are_copies() -> None:
    r = Relay(1)
    data = show_data("a")
    sent = r.put("show", "rota/a", data, source_at=AT)
    assert sent is not None
    data["id"] = "changed by caller"
    sent["data"]["id"] = "changed by reader"  # type: ignore[index]
    snap = r.snapshot(["show"])
    assert snap[0]["data"]["id"] == "a"  # type: ignore[index]
    snap[0]["data"]["id"] = "changed again"  # type: ignore[index]
    assert r.resume(["show"], 1, 0)[1]["data"]["id"] == "a"  # type: ignore[index]
    batch = rows(1, 1)
    r.add_events(batch, source_at=AT)
    batch[0]["id"] = 99
    assert r.snapshot(["events"])[0]["cursor"] == 1


def test_resume() -> None:
    r = Relay(5, ring=3)
    for n in range(1, 6):
        r.put("show", f"rota/{n}", show_data(str(n)), source_at=AT)
    r.put("status", None, STATUS, source_at=AT)  # seq 6
    assert r.resume(["show"], 5, 6) == [{"type": "resumed", "seq": 6}]
    replay = r.resume(["show"], 5, 3)
    assert [m["type"] for m in replay] == ["resumed", "update", "update"]
    assert [m["seq"] for m in replay[1:]] == [4, 5]
    replay = r.resume(["show", "status"], 5, 3)
    assert [m["seq"] for m in replay[1:]] == [4, 5, 6]
    for m in replay:
        valid(m)
    for generation, seq in [(5, 2), (4, 6), (5, 7), (5, -1)]:
        result = r.resume(["show"], generation, seq)
        assert result == r.snapshot(["show"]), (generation, seq)


def test_resume_from_zero_needs_the_first_update() -> None:
    r = Relay(1, ring=2)
    r.put("status", None, STATUS, source_at=AT)
    assert r.resume(["status"], 1, 0)[0] == {"type": "resumed", "seq": 0}
    r.put("status", None, {**STATUS, "x": 1}, source_at=AT)
    r.put("status", None, {**STATUS, "x": 2}, source_at=AT)
    assert r.resume(["status"], 1, 0) == r.snapshot(["status"])


# --- Outbox --------------------------------------------------------------------


def update(seq: int, kind: str, key: str | None = None) -> dict[str, object]:
    message: dict[str, object] = {
        "type": "update",
        "seq": seq,
        "kind": kind,
        "data": {"ok": True, "schema_version": 1},
        "source_at": AT,
    }
    if key is not None:
        message["key"] = key
    return message


def test_outbox_merges_updates_of_the_same_item() -> None:
    box = Outbox(limit=10)
    assert box.push(update(1, "status"))
    assert box.push(update(2, "show", "rota/a"))
    assert box.push(update(3, "show", "rota/b"))
    assert box.push(update(4, "status"))
    assert box.push(update(5, "show", "rota/a"))
    assert len(box) == 3
    assert [m["seq"] for m in box.take()] == [3, 4, 5]
    assert len(box) == 0 and box.take() == []


def test_outbox_never_merges_events_or_other_messages() -> None:
    box = Outbox(limit=10)
    events_update = {**update(1, "events"), "data": [], "cursor": 0}
    box.push(events_update)
    box.push({**events_update, "seq": 2})
    box.push({"type": "snapshot", "seq": 2, "kind": "status", "data": None})
    box.push({"type": "snapshot", "seq": 2, "kind": "status", "data": None})
    box.push({"type": "pong"})
    box.push({"type": "pong"})
    assert len(box) == 6


def test_outbox_reports_an_overflow() -> None:
    box = Outbox(limit=2)
    assert box.push(update(1, "show", "rota/a"))
    assert box.push(update(2, "show", "rota/b"))
    assert box.push(update(3, "show", "rota/a"))
    assert not box.push(update(4, "show", "rota/c"))
    assert len(box) == 3
    assert Outbox().push(update(1, "status")) and QUEUE_LIMIT == 64


# --- Watcher -------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def fake_roadmap(conn: sqlite3.Connection, target: str) -> dict[str, object]:
    return {"target": target, "tasks": len(store.list_tasks(conn, target=target))}


class Versions:
    def __init__(self) -> None:
        self.calls = 0
        self.value: dict[str, object] = {"agents": {}}

    def __call__(self) -> dict[str, object]:
        self.calls += 1
        return dict(self.value)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


def watcher(
    reader: sqlite3.Connection,
    home: Path,
    *,
    r: Relay | None = None,
    versions_fn: Callable[[], Mapping[str, object]] | None = None,
    roadmap_fn: Callable[
        [sqlite3.Connection, str], Mapping[str, object]
    ] = fake_roadmap,
    clock: Clock | None = None,
) -> Watcher:
    return Watcher(
        reader,
        r or Relay(1),
        rota_home=home,
        targets=["rota", "other"],
        roadmap=roadmap_fn,
        versions=versions_fn or Versions(),
        version_files=[home / "agents.json", home / "latest.json"],
        clock=clock or Clock(),
    )


def transition(
    writer: sqlite3.Connection, task_id: str, old: TaskState, new: TaskState
) -> None:
    store.transition(writer, task_id, old, new, actor="test", at=AT)


def test_prime_publishes_everything_in_order(
    writer: sqlite3.Connection, reader: sqlite3.Connection, home: Path
) -> None:
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    store.insert_task(writer, make_task("b", TaskState.PREPARED, target="other"))
    transition(writer, "a", TaskState.PREPARED, TaskState.RESERVED)
    w = watcher(reader, home)
    messages = w.prime()
    for m in messages:
        valid(m)
    shape = [(m["kind"], m.get("key")) for m in messages]
    assert shape == [
        ("status", None),
        ("doctor_checks", None),
        ("show", "rota/a"),
        ("show", "other/b"),
        ("events", None),
        ("roadmap", "rota"),
        ("roadmap", "other"),
        ("versions", None),
    ]
    assert all(m["type"] == "update" and m["source_at"] == AT for m in messages)
    assert [m["seq"] for m in messages] == list(range(1, 9))
    status, doctor, show_a = messages[0], messages[1], messages[2]
    assert status["data"] == roundtrip(
        relay.wrap("status", relay.status_body(reader, now=NOW))
    )
    assert doctor["data"] == roundtrip(
        relay.wrap("doctor_checks", relay.doctor_checks_body(reader, now=NOW))
    )
    task_a = store.get_task(reader, "a")
    assert show_a["data"] == roundtrip(
        relay.wrap(
            "show", show.show_task(reader, task_a, config.target_paths(home, "rota"))
        )
    )
    assert messages[4]["cursor"] == messages[4]["data"][-1]["id"]  # type: ignore[index]
    assert messages[5]["data"] == {
        "ok": True,
        "schema_version": 1,
        "target": "rota",
        "tasks": 1,
    }
    assert messages[7]["data"] == {"ok": True, "schema_version": 2, "agents": {}}


def test_poll_db_does_nothing_without_a_commit(
    writer: sqlite3.Connection, reader: sqlite3.Connection, home: Path
) -> None:
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    versions_fn = Versions()
    w = watcher(reader, home, versions_fn=versions_fn)
    w.prime()
    assert w.poll_db() == []
    assert w.poll_db() == []
    assert versions_fn.calls == 1


def test_poll_db_sends_what_a_commit_changed(
    writer: sqlite3.Connection, reader: sqlite3.Connection, home: Path
) -> None:
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    store.insert_task(writer, make_task("b", TaskState.PREPARED))
    versions_fn = Versions()
    r = Relay(1)
    w = watcher(reader, home, r=r, versions_fn=versions_fn)
    w.prime()
    before = r.seq
    transition(writer, "a", TaskState.PREPARED, TaskState.RESERVED)
    messages = w.poll_db()
    for m in messages:
        valid(m)
    kinds = [(m["kind"], m.get("key")) for m in messages]
    assert ("status", None) in kinds
    assert ("show", "rota/a") in kinds
    assert ("show", "rota/b") not in kinds  # rebuilt, but unchanged
    assert ("versions", None) not in kinds and versions_fn.calls == 1
    new_events = [m for m in messages if m["kind"] == "events"]
    assert len(new_events) == 1
    assert [e["to_state"] for e in new_events[0]["data"]] == ["reserved"]  # type: ignore[union-attr]
    assert [m["seq"] for m in messages] == list(range(before + 1, r.seq + 1))
    assert w.poll_db() == []


def test_poll_db_rebuilds_only_active_or_changed_tasks(
    writer: sqlite3.Connection,
    reader: sqlite3.Connection,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.insert_task(writer, make_task("done", TaskState.PREPARED))
    transition(writer, "done", TaskState.PREPARED, TaskState.DISCARDED)
    store.insert_task(writer, make_task("live", TaskState.PREPARED))
    w = watcher(reader, home)
    w.prime()
    built: list[str] = []
    real = show.show_task

    def spy(conn: sqlite3.Connection, task: Task, paths: object) -> dict[str, object]:
        built.append(task.id)
        return real(conn, task, paths)  # type: ignore[arg-type]

    monkeypatch.setattr(show, "show_task", spy)
    store.add_pause(writer, "x", since=AT)
    w.poll_db()
    assert built == ["live"]
    built.clear()
    store.insert_task(writer, make_task("new", TaskState.PREPARED))
    messages = w.poll_db()
    assert sorted(built) == ["live", "new"]
    assert ("show", "rota/new") in [(m["kind"], m.get("key")) for m in messages]


def test_poll_db_removes_a_vanished_task(
    writer: sqlite3.Connection, reader: sqlite3.Connection, home: Path
) -> None:
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    w = watcher(reader, home)
    w.prime()
    with store.transaction(writer):
        writer.execute("DELETE FROM events WHERE task_id = 'a'")
        writer.execute("DELETE FROM tasks WHERE id = 'a'")
    messages = w.poll_db()
    removed = [m for m in messages if m["kind"] == "show"]
    assert removed == [
        {
            "type": "update",
            "seq": removed[0]["seq"],
            "kind": "show",
            "key": "rota/a",
            "data": None,
            "source_at": AT,
        }
    ]


def test_events_are_read_in_pages(
    writer: sqlite3.Connection,
    reader: sqlite3.Connection,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(events, "PAGE_SIZE", 2)
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    transition(writer, "a", TaskState.PREPARED, TaskState.RESERVED)
    transition(writer, "a", TaskState.RESERVED, TaskState.RUNNING)
    transition(writer, "a", TaskState.RUNNING, TaskState.JUDGING)
    w = watcher(reader, home)
    batches = [m for m in w.prime() if m["kind"] == "events"]
    assert [len(m["data"]) for m in batches] == [2, 1]  # type: ignore[arg-type]
    ids = [e["id"] for m in batches for e in m["data"]]  # type: ignore[union-attr]
    assert ids == sorted(ids) and len(set(ids)) == 3
    assert batches[-1]["cursor"] == ids[-1]


def test_roadmap_errors_become_contract_errors(
    reader: sqlite3.Connection, home: Path
) -> None:
    problem = roadmap.Problem(where="phase[0]", reason="missing id")

    def failing(conn: sqlite3.Connection, target: str) -> dict[str, object]:
        if target == "rota":
            raise roadmap.RoadmapError("invalid_roadmap", "bad", (problem,))
        raise RuntimeError("boom /Users/someone")

    w = watcher(reader, home, roadmap_fn=failing)
    by_key = {m.get("key"): m for m in w.prime() if m["kind"] == "roadmap"}
    assert by_key["rota"]["data"] == {
        "ok": False,
        "schema_version": 1,
        "error": "invalid_roadmap",
        "message": "bad",
        "problems": [asdict(problem)],
    }
    assert by_key["other"]["data"] == {
        "ok": False,
        "schema_version": 1,
        "error": "internal",
        "message": "로드맵을 읽지 못했습니다.",
    }


def test_roadmap_missing_ref_has_no_problems(
    reader: sqlite3.Connection, home: Path
) -> None:
    def failing(conn: sqlite3.Connection, target: str) -> dict[str, object]:
        raise roadmap.RoadmapError("no_ref", "no ref")

    w = watcher(reader, home, roadmap_fn=failing)
    data = [m for m in w.prime() if m["kind"] == "roadmap"][0]["data"]
    assert data == {
        "ok": False,
        "schema_version": 1,
        "error": "no_ref",
        "message": "no ref",
    }


@pytest.mark.parametrize(
    ("exc", "error", "message"),
    [
        (versions.VersionsError("pins missing"), "refused", "pins missing"),
        (config.ConfigError("bad config"), "refused", "bad config"),
        (RuntimeError("boom"), "internal", "버전을 읽지 못했습니다."),
    ],
)
def test_versions_errors_become_contract_errors(
    reader: sqlite3.Connection,
    home: Path,
    exc: Exception,
    error: str,
    message: str,
) -> None:
    def failing() -> dict[str, object]:
        raise exc

    w = watcher(reader, home, versions_fn=failing)
    data = [m for m in w.prime() if m["kind"] == "versions"][0]["data"]
    assert data == {
        "ok": False,
        "schema_version": 2,
        "error": error,
        "message": message,
    }


def test_poll_files_follows_the_version_files_and_the_clock(
    writer: sqlite3.Connection, reader: sqlite3.Connection, home: Path
) -> None:
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    transition(writer, "a", TaskState.PREPARED, TaskState.RESERVED)
    clock = Clock()
    versions_fn = Versions()
    w = watcher(reader, home, versions_fn=versions_fn, clock=clock)
    (home / "latest.json").write_text("{}")
    w.prime()
    assert w.poll_files() == []
    clock.now = NOW + timedelta(seconds=30)
    messages = w.poll_files()
    assert [m["kind"] for m in messages] == ["status"]
    assert messages[0]["source_at"] == clock.now.isoformat()
    assert versions_fn.calls == 1
    (home / "agents.json").write_text("{}")
    versions_fn.value = {"agents": {"claude": {}}}
    messages = w.poll_files()
    assert [m["kind"] for m in messages] == ["versions"]
    assert versions_fn.calls == 2
    (home / "latest.json").unlink()
    assert w.poll_files() == [] and versions_fn.calls == 3


def test_poll_files_rereads_the_roadmap(reader: sqlite3.Connection, home: Path) -> None:
    seen = {"n": 0}

    def changing(conn: sqlite3.Connection, target: str) -> dict[str, object]:
        seen["n"] += 1
        return {"target": target, "n": seen["n"] // 3 if target == "rota" else 0}

    w = watcher(reader, home, roadmap_fn=changing)
    w.prime()
    messages = w.poll_files()
    assert [(m["kind"], m.get("key")) for m in messages] == [("roadmap", "rota")]


# --- RelayServer ---------------------------------------------------------------


class Peer:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        task: asyncio.Task[None],
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.task = task

    async def send(self, message: object) -> None:
        line = message if isinstance(message, bytes) else json.dumps(message).encode()
        self.writer.write(line if line.endswith(b"\n") else line + b"\n")
        await self.writer.drain()

    async def read(self) -> dict[str, object]:
        line = await asyncio.wait_for(self.reader.readline(), 5)
        assert line.endswith(b"\n"), line
        message = json.loads(line)
        assert (
            line
            == (
                json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode()
        )
        return valid(message)  # type: ignore[return-value]

    async def read_until(self, kind: str) -> list[dict[str, object]]:
        out = [await self.read()]
        while out[-1]["type"] != kind:
            out.append(await self.read())
        return out

    async def closed(self) -> bool:
        data = await asyncio.wait_for(self.reader.read(), 5)
        await asyncio.wait_for(self.task, 5)
        self.writer.close()
        return data == b""

    async def hello(self) -> dict[str, object]:
        await self.send({"type": "hello", "protocol": PROTOCOL})
        return await self.read()


async def connect(server: RelayServer) -> Peer:
    near, far = socket.socketpair()
    server_reader, server_writer = await asyncio.open_connection(
        sock=near, limit=MAX_LINE
    )
    task = asyncio.create_task(server.handle(server_reader, server_writer))
    reader, writer = await asyncio.open_connection(sock=far)
    return Peer(reader, writer, task)


def seeded() -> Relay:
    r = Relay(9)
    r.put("status", None, STATUS, source_at=AT)
    r.put("show", "rota/a", show_data("a"), source_at=AT)
    return r


def test_hello() -> None:
    async def main() -> None:
        peer = await connect(RelayServer(seeded()))
        assert await peer.hello() == {
            "type": "hello",
            "protocol": PROTOCOL,
            "relay_gen": 9,
            "contracts": CONTRACTS,
        }
        peer.writer.close()
        await asyncio.wait_for(peer.task, 5)

    asyncio.run(main())


@pytest.mark.parametrize(
    "first",
    [
        {"type": "subscribe", "kinds": ["status"]},
        {"type": "ping"},
        {"type": "hello"},
        {"type": "hello", "protocol": 1, "extra": True},
        {"type": "hello", "protocol": "1"},
        {"type": "hello", "protocol": True},
        ["hello"],
        b"not json",
        b"\xff\xfe\n",
    ],
)
def test_a_bad_first_line_is_refused(first: object) -> None:
    async def main() -> None:
        peer = await connect(RelayServer(seeded()))
        await peer.send(first)
        assert await peer.read() == {"type": "error", "code": "bad_request"}
        assert await peer.closed()

    asyncio.run(main())


def test_another_protocol_is_refused() -> None:
    async def main() -> None:
        peer = await connect(RelayServer(seeded()))
        await peer.send({"type": "hello", "protocol": 2})
        assert await peer.read() == {
            "type": "error",
            "code": "protocol_mismatch",
            "protocol": PROTOCOL,
        }
        assert await peer.closed()

    asyncio.run(main())


def test_a_long_line_is_refused() -> None:
    async def main() -> None:
        peer = await connect(RelayServer(seeded(), max_line=64))
        await peer.send(b'{"type":"hello","protocol":1,"pad":"' + b"x" * 80 + b'"}')
        assert await peer.read() == {"type": "error", "code": "line_too_long"}
        assert await peer.closed()

    asyncio.run(main())


def test_a_line_of_exactly_max_line_is_read() -> None:
    async def main() -> None:
        line = json.dumps({"type": "hello", "protocol": 1}).encode()
        server = RelayServer(seeded(), max_line=len(line) + 1)
        peer = await connect(server)
        await peer.send(line)
        assert (await peer.read())["type"] == "hello"
        peer.writer.close()
        await asyncio.wait_for(peer.task, 5)

    asyncio.run(main())


def test_subscribe_sends_a_snapshot() -> None:
    async def main() -> None:
        r = seeded()
        peer = await connect(RelayServer(r))
        await peer.hello()
        await peer.send({"type": "subscribe", "kinds": ["show", "status"]})
        assert await peer.read_until("snapshot_end") == r.snapshot(["show", "status"])
        peer.writer.close()
        await asyncio.wait_for(peer.task, 5)

    asyncio.run(main())


def test_subscribe_resumes() -> None:
    async def main() -> None:
        r = seeded()
        peer = await connect(RelayServer(r))
        await peer.hello()
        await peer.send(
            {
                "type": "subscribe",
                "kinds": ["show"],
                "resume": {"relay_gen": 9, "seq": 1},
            }
        )
        assert await peer.read() == {"type": "resumed", "seq": 1}
        assert await peer.read() == r.resume(["show"], 9, 1)[1]
        await peer.send({"type": "ping"})
        assert await peer.read() == {"type": "pong"}
        peer.writer.close()
        await asyncio.wait_for(peer.task, 5)

    asyncio.run(main())


@pytest.mark.parametrize(
    "request_",
    [
        {"type": "subscribe", "kinds": []},
        {"type": "subscribe", "kinds": ["status", "status"]},
        {"type": "subscribe", "kinds": ["doctor"]},
        {"type": "subscribe", "kinds": "status"},
        {"type": "subscribe"},
        {"type": "subscribe", "kinds": ["status"], "extra": 1},
        {"type": "subscribe", "kinds": ["status"], "resume": {"relay_gen": 9}},
        {
            "type": "subscribe",
            "kinds": ["status"],
            "resume": {"relay_gen": 9, "seq": True},
        },
        {
            "type": "subscribe",
            "kinds": ["status"],
            "resume": {"relay_gen": 9, "seq": -1},
        },
        {
            "type": "subscribe",
            "kinds": ["status"],
            "resume": {"relay_gen": 9, "seq": 1, "x": 1},
        },
        {"type": "ping", "extra": 1},
        {"type": "hello", "protocol": 1},
        {"type": "run", "command": "rota doctor"},
        {"type": "query", "sql": "SELECT 1"},
    ],
)
def test_a_bad_request_after_hello_is_refused(request_: object) -> None:
    async def main() -> None:
        peer = await connect(RelayServer(seeded()))
        await peer.hello()
        await peer.send(request_)
        assert await peer.read() == {"type": "error", "code": "bad_request"}
        assert await peer.closed()

    asyncio.run(main())


def test_a_second_subscribe_is_refused() -> None:
    async def main() -> None:
        peer = await connect(RelayServer(seeded()))
        await peer.hello()
        await peer.send({"type": "subscribe", "kinds": ["status"]})
        await peer.read_until("snapshot_end")
        await peer.send({"type": "subscribe", "kinds": ["show"]})
        assert await peer.read() == {"type": "error", "code": "bad_request"}
        assert await peer.closed()

    asyncio.run(main())


def test_publish_sends_only_subscribed_kinds() -> None:
    async def main() -> None:
        r = seeded()
        server = RelayServer(r)
        status_peer = await connect(server)
        show_peer = await connect(server)
        idle = await connect(server)
        for peer, kinds in [(status_peer, ["status"]), (show_peer, ["show"])]:
            await peer.hello()
            await peer.send({"type": "subscribe", "kinds": kinds})
            await peer.read_until("snapshot_end")
        await idle.hello()
        changed = r.put("status", None, {**STATUS, "x": 1}, source_at=AT)
        shown = r.put("show", "rota/b", show_data("b"), source_at=AT)
        server.publish([changed, shown])  # type: ignore[list-item]
        assert await status_peer.read() == changed
        assert await show_peer.read() == shown
        await idle.send({"type": "ping"})
        assert await idle.read() == {"type": "pong"}
        for peer in (status_peer, show_peer, idle):
            peer.writer.close()
            await asyncio.wait_for(peer.task, 5)

    asyncio.run(main())


def test_an_overflow_resends_a_snapshot() -> None:
    async def main() -> None:
        r = seeded()
        server = RelayServer(r, queue_limit=2)
        peer = await connect(server)
        await peer.hello()
        await peer.send({"type": "subscribe", "kinds": ["show"]})
        await peer.read_until("snapshot_end")
        updates = [
            r.put("show", f"rota/{n}", show_data(str(n)), source_at=AT)
            for n in range(5)
        ]
        server.publish(updates)  # type: ignore[arg-type]
        received = await peer.read_until("snapshot_end")
        assert received == r.snapshot(["show"])
        assert {m.get("key") for m in received[:-1]} == {
            "rota/a",
            *(f"rota/{n}" for n in range(5)),
        }
        later = r.put("show", "rota/a", None, source_at=AT)
        server.publish([later])  # type: ignore[list-item]
        assert await peer.read() == later
        peer.writer.close()
        await asyncio.wait_for(peer.task, 5)

    asyncio.run(main())


def test_merged_updates_arrive_once() -> None:
    async def main() -> None:
        r = seeded()
        server = RelayServer(r)
        peer = await connect(server)
        await peer.hello()
        await peer.send({"type": "subscribe", "kinds": ["status"]})
        await peer.read_until("snapshot_end")
        first = r.put("status", None, {**STATUS, "x": 1}, source_at=AT)
        second = r.put("status", None, {**STATUS, "x": 2}, source_at=AT)
        server.publish([first, second])  # type: ignore[list-item]
        assert await peer.read() == second
        await peer.send({"type": "ping"})
        assert await peer.read() == {"type": "pong"}
        peer.writer.close()
        await asyncio.wait_for(peer.task, 5)

    asyncio.run(main())


def test_a_stuck_reader_is_cut_off() -> None:
    async def main() -> None:
        r = seeded()
        server = RelayServer(r, write_timeout=0.2, queue_limit=1000)
        peer = await connect(server)
        await peer.hello()
        await peer.send({"type": "subscribe", "kinds": ["show"]})
        await peer.read_until("snapshot_end")
        big = "x" * 200_000
        updates = [
            r.put("show", f"rota/{n}", {**show_data(str(n)), "pad": big}, source_at=AT)
            for n in range(40)
        ]
        server.publish(updates)  # type: ignore[arg-type]
        await asyncio.wait_for(peer.task, 5)
        drained = 0
        while chunk := await asyncio.wait_for(peer.reader.read(1 << 16), 5):
            drained += len(chunk)
        assert drained < 40 * 200_000  # cut off before everything was written
        peer.writer.close()
        other = await connect(server)
        assert (await other.hello())["type"] == "hello"
        other.writer.close()
        await asyncio.wait_for(other.task, 5)

    asyncio.run(main())


def test_a_silent_peer_is_dropped() -> None:
    async def main() -> None:
        peer = await connect(RelayServer(seeded(), ping_timeout=0.2))
        await peer.hello()
        assert await peer.closed()

    asyncio.run(main())


def test_pings_keep_a_peer() -> None:
    async def main() -> None:
        peer = await connect(RelayServer(seeded(), ping_timeout=1.0))
        await peer.hello()
        for _ in range(14):
            await asyncio.sleep(0.1)
            await peer.send({"type": "ping"})
            assert await peer.read() == {"type": "pong"}
        assert not peer.task.done()
        peer.writer.close()
        await asyncio.wait_for(peer.task, 5)

    asyncio.run(main())


def test_a_peer_that_vanishes_does_not_disturb_others() -> None:
    async def main() -> None:
        r = seeded()
        server = RelayServer(r)
        gone = await connect(server)
        stays = await connect(server)
        for peer in (gone, stays):
            await peer.hello()
            await peer.send({"type": "subscribe", "kinds": ["status"]})
            await peer.read_until("snapshot_end")
        gone.writer.transport.abort()
        await asyncio.wait_for(gone.task, 5)
        changed = r.put("status", None, {**STATUS, "x": 3}, source_at=AT)
        server.publish([changed])  # type: ignore[list-item]
        assert await stays.read() == changed
        stays.writer.close()
        await asyncio.wait_for(stays.task, 5)

    asyncio.run(main())


# --- run -----------------------------------------------------------------------


class FakeUnixServer:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


def test_run_serves_publishes_and_cleans_up(
    writer: sqlite3.Connection,
    reader: sqlite3.Connection,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[tuple[object, str]] = []
    fake = FakeUnixServer()

    async def start_unix_server(
        handler: object, path: str, *, limit: int
    ) -> FakeUnixServer:
        assert limit == MAX_LINE
        Path(path).write_text("")
        os.chmod(path, 0o666)
        started.append((handler, path))
        return fake

    monkeypatch.setattr(asyncio, "start_unix_server", start_unix_server)
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    r = Relay(4)
    server = RelayServer(r)
    published: list[list[Mapping[str, object]]] = []
    real_publish = server.publish

    def spy(messages: list[Mapping[str, object]]) -> None:
        published.append(list(messages))
        real_publish(messages)

    monkeypatch.setattr(server, "publish", spy)
    w = watcher(reader, home, r=r)
    directory = home / "relay"

    async def main() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            relay.run(directory, server, w, db_poll=0.01, file_poll=0.05, stop=stop)
        )
        for _ in range(200):
            await asyncio.sleep(0.01)
            if started:
                break
        socket_path = directory / SOCKET_NAME
        assert started[0][1] == str(socket_path)
        assert mode(directory) == 0o700
        assert mode(socket_path) == 0o600
        transition(writer, "a", TaskState.PREPARED, TaskState.RESERVED)
        for _ in range(200):
            await asyncio.sleep(0.01)
            if any(m["kind"] == "events" for batch in published[1:] for m in batch):
                break
        stop.set()
        await asyncio.wait_for(task, 5)
        assert fake.closed
        assert not socket_path.exists()

    asyncio.run(main())
    first = published[0]
    assert [m["kind"] for m in first][:2] == ["status", "doctor_checks"]
    later = [m for batch in published[1:] for m in batch]
    assert any(m["kind"] == "events" for m in later)
    assert r.seq == sum(len(batch) for batch in published)


def test_run_refuses_a_bad_directory(
    reader: sqlite3.Connection, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(handler: object, path: str, **kwargs: object) -> FakeUnixServer:
        raise AssertionError("must not serve")

    monkeypatch.setattr(asyncio, "start_unix_server", never)
    (home / "relay").write_text("not a directory")
    r = Relay(1)
    with pytest.raises(RelayError):
        asyncio.run(
            relay.run(home / "relay", RelayServer(r), watcher(reader, home, r=r))
        )


def test_a_long_but_allowed_line_is_parsed() -> None:
    async def main() -> None:
        peer = await connect(RelayServer(seeded()))
        await peer.hello()
        await peer.send({"type": "ping", "pad": "x" * 200_000})
        assert await peer.read() == {"type": "error", "code": "bad_request"}
        assert await peer.closed()

    asyncio.run(main())


def test_resume_from_another_generation_gets_a_snapshot() -> None:
    async def main() -> None:
        r = seeded()
        peer = await connect(RelayServer(r))
        await peer.hello()
        await peer.send(
            {
                "type": "subscribe",
                "kinds": ["status"],
                "resume": {"relay_gen": 8, "seq": 1},
            }
        )
        assert await peer.read_until("snapshot_end") == r.snapshot(["status"])
        peer.writer.close()
        await asyncio.wait_for(peer.task, 5)

    asyncio.run(main())


def test_the_watcher_never_runs_doctor(
    writer: sqlite3.Connection,
    reader: sqlite3.Connection,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rota import doctor

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("the relay must not run doctor")

    monkeypatch.setattr(doctor, "run_doctor", forbidden)
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    w = watcher(reader, home)
    w.prime()
    store.add_pause(writer, "x", since=AT)
    w.poll_db()
    w.poll_files()


def test_a_task_that_closes_is_rebuilt_once(
    writer: sqlite3.Connection,
    reader: sqlite3.Connection,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.insert_task(writer, make_task("a", TaskState.PREPARED))
    w = watcher(reader, home)
    w.prime()
    built: list[str] = []
    real = show.show_task

    def spy(conn: sqlite3.Connection, task: Task, paths: object) -> dict[str, object]:
        built.append(task.id)
        return real(conn, task, paths)  # type: ignore[arg-type]

    monkeypatch.setattr(show, "show_task", spy)
    transition(writer, "a", TaskState.PREPARED, TaskState.DISCARDED)
    messages = w.poll_db()
    assert built == ["a"]
    assert ("show", "rota/a") in [(m["kind"], m.get("key")) for m in messages]
    built.clear()
    store.add_pause(writer, "x", since=AT)
    w.poll_db()
    assert built == []


def test_a_version_file_rewritten_with_the_same_size_counts(
    reader: sqlite3.Connection, home: Path
) -> None:
    versions_fn = Versions()
    (home / "agents.json").write_text('{"a":1}')
    os.utime(home / "agents.json", ns=(1_000_000_000, 1_000_000_000))
    w = watcher(reader, home, versions_fn=versions_fn)
    w.prime()
    (home / "agents.json").write_text('{"a":2}')
    os.utime(home / "agents.json", ns=(2_000_000_000, 2_000_000_000))
    versions_fn.value = {"agents": {"a": 2}}
    assert [m["kind"] for m in w.poll_files()] == ["versions"]
