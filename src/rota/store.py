"""SQLite state store: schema, migrations, transactions and state transitions."""

import json
import sqlite3
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from rota import models
from rota.models import (
    CheckLevel,
    DoctorCheck,
    Effort,
    FailureReason,
    Gate,
    GateResult,
    Grade,
    Lane,
    Lock,
    Outcome,
    Pause,
    Run,
    Task,
    TaskState,
)

# MIGRATIONS[n] upgrades the schema from user_version n to n + 1.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            target TEXT NOT NULL,
            title TEXT NOT NULL,
            grade TEXT NOT NULL,
            lane TEXT NOT NULL,
            model TEXT NOT NULL,
            effort TEXT,
            state TEXT NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 0,
            timeout_sec INTEGER NOT NULL,
            base_sha TEXT,
            test_sha TEXT,
            depends_on TEXT,
            worktree TEXT,
            pr_url TEXT,
            slot_expires_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE runs (
            run_id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL REFERENCES tasks(id),
            attempt INTEGER NOT NULL,
            lane TEXT NOT NULL,
            model TEXT NOT NULL,
            effort TEXT,
            pid INTEGER,
            pid_started_at TEXT,
            started_at TEXT,
            ended_at TEXT,
            exit_code INTEGER,
            outcome TEXT,
            failure_reason TEXT
        )""",
        """CREATE TABLE locks (
            target TEXT NOT NULL,
            path_glob TEXT NOT NULL,
            task_id TEXT NOT NULL REFERENCES tasks(id),
            PRIMARY KEY (target, path_glob, task_id)
        )""",
        """CREATE TABLE gate_results (
            task_id TEXT, attempt INTEGER, gate TEXT,
            passed INTEGER, detail TEXT, at TEXT,
            PRIMARY KEY (task_id, attempt, gate)
        )""",
        """CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT, from_state TEXT, to_state TEXT,
            actor TEXT, note TEXT, at TEXT
        )""",
    ),
    ("ALTER TABLE tasks ADD COLUMN pushed_sha TEXT",),
    ("ALTER TABLE tasks ADD COLUMN gated_sha TEXT",),
    ("ALTER TABLE runs ADD COLUMN kill_requested_at TEXT",),
    (
        """CREATE TABLE pauses (
            reason TEXT PRIMARY KEY,
            since TEXT NOT NULL,
            note TEXT
        )""",
        """CREATE TABLE doctor_checks (
            target TEXT NOT NULL,
            item TEXT NOT NULL,
            level TEXT NOT NULL,
            detail TEXT,
            at TEXT NOT NULL,
            PRIMARY KEY (target, item)
        )""",
    ),
    (
        """CREATE TABLE tracking_targets (
            target TEXT PRIMARY KEY,
            repository TEXT NOT NULL,
            imported_at TEXT NOT NULL
        )""",
        """CREATE TABLE tracking_projects (
            target TEXT NOT NULL REFERENCES tracking_targets(target),
            key TEXT NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            PRIMARY KEY (target, key)
        )""",
        """CREATE TABLE tracking_records (
            target TEXT NOT NULL,
            record_id TEXT NOT NULL,
            title TEXT NOT NULL,
            kind TEXT NOT NULL,
            completion_owner TEXT NOT NULL,
            project_key TEXT NOT NULL,
            issue_url TEXT,
            branch TEXT,
            pr_url TEXT,
            accepted_at TEXT,
            PRIMARY KEY (target, record_id),
            FOREIGN KEY (target, project_key) REFERENCES tracking_projects(target, key)
        )""",
        """CREATE TABLE tracking_tasks (
            target TEXT NOT NULL,
            task_id TEXT NOT NULL,
            record_id TEXT NOT NULL,
            PRIMARY KEY (target, task_id),
            FOREIGN KEY (target, record_id)
                REFERENCES tracking_records(target, record_id)
        )""",
        """CREATE TABLE tracking_aliases (
            target TEXT NOT NULL,
            alias TEXT NOT NULL,
            record_id TEXT NOT NULL,
            PRIMARY KEY (target, alias),
            FOREIGN KEY (target, record_id)
                REFERENCES tracking_records(target, record_id)
        )""",
        """CREATE TABLE tracking_state (
            target TEXT NOT NULL,
            record_id TEXT NOT NULL,
            verified TEXT,
            verified_at TEXT,
            failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            PRIMARY KEY (target, record_id),
            FOREIGN KEY (target, record_id)
                REFERENCES tracking_records(target, record_id)
        )""",
        """CREATE TABLE tracking_runs (
            target TEXT PRIMARY KEY,
            last_at TEXT NOT NULL,
            last_success_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT
        )""",
    ),
    (
        "ALTER TABLE tasks ADD COLUMN milestone TEXT",
        "ALTER TABLE tasks ADD COLUMN replaces TEXT",
    ),
    (
        """CREATE TABLE suite_runs (
            task_id TEXT, attempt INTEGER, gate TEXT,
            full INTEGER, groups TEXT, reasons TEXT, failed_tests TEXT, at TEXT,
            PRIMARY KEY (task_id, attempt, gate)
        )""",
    ),
    (
        "ALTER TABLE events ADD COLUMN kind TEXT",
        "ALTER TABLE events ADD COLUMN session_id TEXT",
        "ALTER TABLE events ADD COLUMN target TEXT",
    ),
    ("ALTER TABLE tracking_records ADD COLUMN cancelled_at TEXT",),
    (
        """CREATE TABLE notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target TEXT NOT NULL,
            text TEXT NOT NULL,
            bg_id INTEGER,
            exit_code INTEGER,
            out_path TEXT,
            created_at TEXT NOT NULL,
            delivered_at TEXT
        )""",
    ),
)


WAIT_KINDS = ("wait_start", "wait_end")
MAIN_EVENT_KINDS = ("session_start", "resume_spawned", "resume_stuck", "bundle_end")


class StoreError(Exception):
    """Base class for state store errors."""


class SchemaTooNewError(StoreError):
    """The database has a newer schema than this code knows."""


class TaskNotFoundError(StoreError):
    """No task has the given id."""


class IllegalTransitionError(StoreError):
    """The transition table does not allow this transition."""


class StateMismatchError(StoreError):
    """The task is not in the state the caller expected."""


class RunNotFoundError(StoreError):
    """No run has the given id."""


def connect(path: Path) -> sqlite3.Connection:
    """Open the database, creating parents, and migrate it to the latest schema."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        deadline = time.monotonic() + 5
        while True:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError as exc:
                # Concurrent first connections can bypass busy_timeout here.
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        conn.execute("PRAGMA foreign_keys = ON")
        migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations and return the resulting schema version."""
    with transaction(conn):
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise SchemaTooNewError(f"Unsupported schema version: {version}")
        while version < len(MIGRATIONS):
            for statement in MIGRATIONS[version]:
                conn.execute(statement)
            version += 1
            conn.execute(f"PRAGMA user_version = {version}")
    return version


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a BEGIN IMMEDIATE transaction, or join the one already open."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def insert_task(conn: sqlite3.Connection, task: Task) -> None:
    """Insert a new task."""
    conn.execute(
        """INSERT INTO tasks (
            id, target, title, grade, lane, model, effort, state, attempt,
            timeout_sec, base_sha, test_sha, depends_on, worktree, pr_url,
            slot_expires_at, created_at, updated_at, pushed_sha, gated_sha,
            milestone, replaces
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            task.id,
            task.target,
            task.title,
            task.grade.value,
            task.lane.value,
            task.model,
            task.effort.value if task.effort is not None else None,
            task.state.value,
            task.attempt,
            task.timeout_sec,
            task.base_sha,
            task.test_sha,
            json.dumps(list(task.depends_on)),
            task.worktree,
            task.pr_url,
            task.slot_expires_at,
            task.created_at,
            task.updated_at,
            task.pushed_sha,
            task.gated_sha,
            task.milestone,
            task.replaces,
        ),
    )


def get_task(conn: sqlite3.Connection, task_id: str) -> Task | None:
    """Return a task, or None if there is no such task."""
    cursor = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
    row = cursor.fetchone()
    if row is None:
        return None
    return _task_from_row(cursor, row)


def find_replacing(conn: sqlite3.Connection, task_id: str) -> str | None:
    """Return the id of the task whose replaces names task_id, or None."""
    row = conn.execute(
        "SELECT id FROM tasks WHERE replaces = ? ORDER BY created_at, id LIMIT 1",
        (task_id,),
    ).fetchone()
    return row[0] if row is not None else None


def _task_from_row(cursor: sqlite3.Cursor, row: tuple[object, ...]) -> Task:
    """Restore a task's enum and sequence fields from a database row."""
    fields = dict(zip((column[0] for column in cursor.description), row, strict=True))
    fields["grade"] = Grade(fields["grade"])
    fields["lane"] = Lane(fields["lane"])
    fields["state"] = TaskState(fields["state"])
    if fields["effort"] is not None:
        fields["effort"] = Effort(fields["effort"])
    fields["depends_on"] = (
        tuple(json.loads(fields["depends_on"]))
        if fields["depends_on"] is not None
        else ()
    )
    return Task(**fields)


def transition(
    conn: sqlite3.Connection,
    task_id: str,
    expected: TaskState,
    new: TaskState,
    *,
    actor: str,
    note: str | None = None,
    at: str | None = None,
) -> None:
    """Move a task from expected to new, atomically with its event and lock release.

    Join the caller's transaction if one is open. If the caller catches an error
    and continues, earlier statements in that transaction remain in effect.
    The caller must roll back the transaction after catching an error.
    """
    if not models.can_transition(expected, new):
        raise IllegalTransitionError(f"Illegal transition: {expected} -> {new}")
    if at is None:
        at = datetime.now(UTC).isoformat()
    with transaction(conn):
        cursor = conn.execute(
            "UPDATE tasks SET state = ?, updated_at = ? WHERE id = ? AND state = ?",
            (new.value, at, task_id, expected.value),
        )
        if cursor.rowcount == 0:
            row = conn.execute(
                "SELECT state FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskNotFoundError(task_id)
            raise StateMismatchError(
                f"Task {task_id}: expected {expected}, found {row[0]}"
            )
        conn.execute(
            """INSERT INTO events (task_id, from_state, to_state, actor, note, at)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (task_id, expected.value, new.value, actor, note, at),
        )
        if new in models.TERMINAL_STATES:
            conn.execute("DELETE FROM locks WHERE task_id = ?", (task_id,))


def update_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    at: str | None = None,
    **fields: object,
) -> None:
    """Set non-state fields of a task and its updated_at."""
    allowed = (
        "attempt",
        "base_sha",
        "test_sha",
        "worktree",
        "pr_url",
        "pushed_sha",
        "gated_sha",
        "slot_expires_at",
    )
    if not fields or any(name not in allowed for name in fields):
        raise StoreError("Expected one or more allowed non-state task fields")
    names = [name for name in allowed if name in fields]
    assignments = ", ".join(f"{name} = ?" for name in names)
    if at is None:
        at = datetime.now(UTC).isoformat()
    with transaction(conn):
        cursor = conn.execute(
            f"UPDATE tasks SET {assignments}, updated_at = ? WHERE id = ?",
            (*[fields[name] for name in names], at, task_id),
        )
        if cursor.rowcount == 0:
            raise TaskNotFoundError(task_id)


def list_tasks(
    conn: sqlite3.Connection,
    *,
    states: Iterable[TaskState] | None = None,
    target: str | None = None,
) -> tuple[Task, ...]:
    """Return tasks ordered by created_at, then id."""
    clauses: list[str] = []
    values: list[object] = []
    if states is not None:
        state_values = tuple(state.value for state in states)
        if not state_values:
            return ()
        placeholders = ", ".join("?" for _ in state_values)
        clauses.append(f"state IN ({placeholders})")
        values.extend(state_values)
    if target is not None:
        clauses.append("target = ?")
        values.append(target)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    cursor = conn.execute(f"SELECT * FROM tasks{where} ORDER BY created_at, id", values)
    return tuple(_task_from_row(cursor, row) for row in cursor)


def add_locks(
    conn: sqlite3.Connection, target: str, task_id: str, globs: Iterable[str]
) -> None:
    """Register a task's locks, all or none. Existing ones are kept."""
    with transaction(conn):
        conn.executemany(
            """INSERT INTO locks (target, path_glob, task_id) VALUES (?, ?, ?)
            ON CONFLICT (target, path_glob, task_id) DO NOTHING""",
            ((target, path_glob, task_id) for path_glob in globs),
        )


def list_locks(conn: sqlite3.Connection, target: str) -> tuple[Lock, ...]:
    """Return a target's locks ordered by task_id, then path_glob."""
    rows = conn.execute(
        """SELECT target, path_glob, task_id FROM locks
        WHERE target = ? ORDER BY task_id, path_glob""",
        (target,),
    )
    return tuple(
        Lock(target=target, path_glob=path_glob, task_id=task_id)
        for target, path_glob, task_id in rows
    )


def insert_run(conn: sqlite3.Connection, run: Run) -> int:
    """Insert a run and return its run_id. The run's own run_id is ignored."""
    cursor = conn.execute(
        """INSERT INTO runs (
            task_id, attempt, lane, model, effort, pid, pid_started_at,
            started_at, ended_at, exit_code, outcome, failure_reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            run.task_id,
            run.attempt,
            run.lane.value,
            run.model,
            run.effort.value if run.effort is not None else None,
            run.pid,
            run.pid_started_at,
            run.started_at,
            run.ended_at,
            run.exit_code,
            run.outcome.value if run.outcome is not None else None,
            run.failure_reason.value if run.failure_reason is not None else None,
        ),
    )
    return cursor.lastrowid


def set_run_process(
    conn: sqlite3.Connection, run_id: int, *, pid: int, pid_started_at: str
) -> None:
    """Record the process of a run."""
    cursor = conn.execute(
        "UPDATE runs SET pid = ?, pid_started_at = ? WHERE run_id = ?",
        (pid, pid_started_at, run_id),
    )
    if cursor.rowcount == 0:
        raise RunNotFoundError(run_id)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    ended_at: str,
    exit_code: int | None,
    outcome: Outcome,
    failure_reason: FailureReason | None = None,
) -> None:
    """Record how a run ended. A run ends only once."""
    with transaction(conn):
        cursor = conn.execute(
            """UPDATE runs
            SET ended_at = ?, exit_code = ?, outcome = ?, failure_reason = ?
            WHERE run_id = ? AND ended_at IS NULL""",
            (
                ended_at,
                exit_code,
                outcome.value,
                failure_reason.value if failure_reason is not None else None,
                run_id,
            ),
        )
        if cursor.rowcount == 0:
            row = conn.execute(
                "SELECT ended_at FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise RunNotFoundError(run_id)
            raise StateMismatchError(f"Run {run_id} already ended at {row[0]}")


def get_run(conn: sqlite3.Connection, run_id: int) -> Run | None:
    """Return the run with this run_id, or None."""
    cursor = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,))
    row = cursor.fetchone()
    return None if row is None else _run_from_row(cursor, row)


def request_kill(conn: sqlite3.Connection, run_id: int, *, at: str) -> bool:
    """Record an abort request on an unfinished run.

    True: the run is unfinished and now has a request (an earlier request is kept,
    not overwritten). False: the run already ended; nothing is written.
    Raises RunNotFoundError for an unknown run_id.
    """
    with transaction(conn):
        cursor = conn.execute(
            """UPDATE runs SET kill_requested_at = COALESCE(kill_requested_at, ?)
            WHERE run_id = ? AND ended_at IS NULL""",
            (at, run_id),
        )
        if cursor.rowcount:
            return True
        if get_run(conn, run_id) is None:
            raise RunNotFoundError(run_id)
        return False


def latest_run(conn: sqlite3.Connection, task_id: str) -> Run | None:
    """Return the task's run with the highest run_id, or None."""
    cursor = conn.execute(
        "SELECT * FROM runs WHERE task_id = ? ORDER BY run_id DESC LIMIT 1",
        (task_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return _run_from_row(cursor, row)


def list_runs(conn: sqlite3.Connection, task_id: str) -> tuple[Run, ...]:
    """Return every run of the task in run_id order."""
    cursor = conn.execute(
        "SELECT * FROM runs WHERE task_id = ? ORDER BY run_id", (task_id,)
    )
    return tuple(_run_from_row(cursor, row) for row in cursor)


def _run_from_row(cursor: sqlite3.Cursor, row: tuple[object, ...]) -> Run:
    """Restore a run's enum fields from a database row."""
    fields = dict(zip((column[0] for column in cursor.description), row, strict=True))
    fields["lane"] = Lane(fields["lane"])
    if fields["effort"] is not None:
        fields["effort"] = Effort(fields["effort"])
    if fields["outcome"] is not None:
        fields["outcome"] = Outcome(fields["outcome"])
    if fields["failure_reason"] is not None:
        fields["failure_reason"] = FailureReason(fields["failure_reason"])
    return Run(**fields)


def record_gate_result(
    conn: sqlite3.Connection,
    task_id: str,
    attempt: int,
    gate: Gate,
    *,
    passed: bool,
    detail: str | None = None,
    at: str | None = None,
) -> None:
    """Record a gate result, replacing an earlier one for the same key."""
    if at is None:
        at = datetime.now(UTC).isoformat()
    conn.execute(
        """INSERT OR REPLACE INTO gate_results
        (task_id, attempt, gate, passed, detail, at) VALUES (?, ?, ?, ?, ?, ?)""",
        (task_id, attempt, gate.value, int(passed), detail, at),
    )


def clear_gate_results(
    conn: sqlite3.Connection, task_id: str, attempt: int, gates: Iterable[Gate]
) -> None:
    """Remove the named gates' results for one attempt of one task."""
    with transaction(conn):
        conn.executemany(
            "DELETE FROM gate_results WHERE task_id = ? AND attempt = ? AND gate = ?",
            ((task_id, attempt, gate.value) for gate in gates),
        )


def gate_results(
    conn: sqlite3.Connection, task_id: str, attempt: int
) -> tuple[GateResult, ...]:
    """Return an attempt's gate results in recording order."""
    rows = conn.execute(
        """SELECT task_id, attempt, gate, passed, detail, at FROM gate_results
        WHERE task_id = ? AND attempt = ? ORDER BY rowid""",
        (task_id, attempt),
    )
    return tuple(
        GateResult(
            task_id=task_id,
            attempt=attempt,
            gate=Gate(gate),
            passed=bool(passed),
            detail=detail,
            at=at,
        )
        for task_id, attempt, gate, passed, detail, at in rows
    )


def add_pause(
    conn: sqlite3.Connection, reason: str, *, since: str, note: str | None = None
) -> bool:
    """Record a pause reason. True: new row. False: already paused, row unchanged."""
    with transaction(conn):
        cursor = conn.execute(
            """INSERT INTO pauses (reason, since, note) VALUES (?, ?, ?)
            ON CONFLICT (reason) DO NOTHING""",
            (reason, since, note),
        )
        return cursor.rowcount > 0


def remove_pause(conn: sqlite3.Connection, reason: str) -> bool:
    """Remove a pause reason. Returns whether a row was removed."""
    with transaction(conn):
        cursor = conn.execute("DELETE FROM pauses WHERE reason = ?", (reason,))
        return cursor.rowcount > 0


def list_pauses(conn: sqlite3.Connection) -> tuple[Pause, ...]:
    """Return pause reasons ordered by reason."""
    rows = conn.execute("SELECT reason, since, note FROM pauses ORDER BY reason")
    return tuple(
        Pause(reason=reason, since=since, note=note) for reason, since, note in rows
    )


def record_doctor_check(
    conn: sqlite3.Connection,
    *,
    target: str,
    item: str,
    level: CheckLevel,
    detail: str | None,
    at: str,
) -> CheckLevel | None:
    """Store a check's latest level atomically and return the previous one, or None."""
    with transaction(conn):
        previous = conn.execute(
            "SELECT level FROM doctor_checks WHERE target = ? AND item = ?",
            (target, item),
        ).fetchone()
        conn.execute(
            """INSERT INTO doctor_checks (target, item, level, detail, at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (target, item) DO UPDATE SET
                level = excluded.level, detail = excluded.detail, at = excluded.at""",
            (target, item, level.value, detail, at),
        )
        return None if previous is None else CheckLevel(previous[0])


def list_doctor_checks(conn: sqlite3.Connection) -> tuple[DoctorCheck, ...]:
    """Return stored checks ordered by target, then item."""
    rows = conn.execute(
        """SELECT target, item, level, detail, at FROM doctor_checks
        ORDER BY target, item"""
    )
    return tuple(
        DoctorCheck(
            target=target, item=item, level=CheckLevel(level), detail=detail, at=at
        )
        for target, item, level, detail, at in rows
    )


# Test selections (technical design 4.14)


@dataclass(frozen=True, slots=True, kw_only=True)
class SuiteRecord:
    """One row of the suite_runs table."""

    task_id: str
    attempt: int
    gate: Gate
    full: bool
    groups: tuple[str, ...]
    reasons: tuple[str, ...]
    failed_tests: tuple[str, ...]
    at: str


def record_suite_run(
    conn: sqlite3.Connection,
    task_id: str,
    attempt: int,
    gate: Gate,
    *,
    full: bool,
    groups: Iterable[str],
    reasons: Iterable[str],
    failed_tests: Iterable[str],
    at: str | None = None,
) -> None:
    """Record a G2 or G2_PRE_PR selection, replacing an earlier one for the key."""
    with transaction(conn):
        conn.execute(
            """INSERT OR REPLACE INTO suite_runs
            (task_id, attempt, gate, full, groups, reasons, failed_tests, at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id,
                attempt,
                gate.value,
                int(full),
                json.dumps(list(groups)),
                json.dumps(list(reasons)),
                json.dumps(list(failed_tests)),
                datetime.now(UTC).isoformat() if at is None else at,
            ),
        )


def suite_run(
    conn: sqlite3.Connection, task_id: str, attempt: int, gate: Gate
) -> SuiteRecord | None:
    """Return the recorded selection of one gate, or None."""
    row = conn.execute(
        """SELECT task_id, attempt, gate, full, groups, reasons, failed_tests, at
        FROM suite_runs WHERE task_id = ? AND attempt = ? AND gate = ?""",
        (task_id, attempt, gate.value),
    ).fetchone()
    if row is None:
        return None
    return SuiteRecord(
        task_id=row[0],
        attempt=row[1],
        gate=Gate(row[2]),
        full=bool(row[3]),
        groups=tuple(json.loads(row[4])),
        reasons=tuple(json.loads(row[5])),
        failed_tests=tuple(json.loads(row[6])),
        at=row[7],
    )


def clear_suite_runs(
    conn: sqlite3.Connection, task_id: str, attempt: int, gates: Iterable[Gate]
) -> None:
    """Remove the named gates' selections for one attempt of one task."""
    with transaction(conn):
        conn.executemany(
            "DELETE FROM suite_runs WHERE task_id = ? AND attempt = ? AND gate = ?",
            ((task_id, attempt, gate.value) for gate in gates),
        )


def record_wait(
    conn: sqlite3.Connection,
    *,
    kind: str,
    target: str,
    session_id: str,
    note: str,
    at: str,
) -> int:
    """Record the start or end of a main session input wait and return its id."""
    if kind not in WAIT_KINDS:
        raise ValueError(f"Invalid wait kind: {kind}")
    with transaction(conn):
        cursor = conn.execute(
            """INSERT INTO events (
                task_id, from_state, to_state, actor, note, at, kind,
                session_id, target
            ) VALUES (NULL, NULL, NULL, 'hook', ?, ?, ?, ?, ?)""",
            (note, at, kind, session_id, target),
        )
        return cursor.lastrowid


def record_main_event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    target: str,
    actor: str,
    at: str,
    session_id: str | None = None,
    note: str | None = None,
) -> int:
    """Record a main session event (ADR 0034) and return its id."""
    if kind not in MAIN_EVENT_KINDS:
        raise ValueError(f"Invalid main event kind: {kind}")
    with transaction(conn):
        cursor = conn.execute(
            """INSERT INTO events (
                task_id, from_state, to_state, actor, note, at, kind,
                session_id, target
            ) VALUES (NULL, NULL, NULL, ?, ?, ?, ?, ?, ?)""",
            (actor, note, at, kind, session_id, target),
        )
        return cursor.lastrowid


@dataclass(frozen=True, slots=True, kw_only=True)
class Notice:
    """One row of the notices table (technical design 5.6)."""

    id: int
    target: str
    text: str
    bg_id: int | None
    exit_code: int | None
    out_path: str | None
    created_at: str
    delivered_at: str | None


def insert_notice(
    conn: sqlite3.Connection,
    *,
    target: str,
    text: str,
    created_at: str,
    bg_id: int | None = None,
    exit_code: int | None = None,
    out_path: str | None = None,
) -> int:
    """Queue one notice and return its id."""
    with transaction(conn):
        cursor = conn.execute(
            """INSERT INTO notices
            (target, text, bg_id, exit_code, out_path, created_at)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (target, text, bg_id, exit_code, out_path, created_at),
        )
        return cursor.lastrowid


def pending_notices(conn: sqlite3.Connection, *, target: str) -> tuple[Notice, ...]:
    """Return the target's undelivered notices in id order."""
    rows = conn.execute(
        """SELECT id, target, text, bg_id, exit_code, out_path, created_at, delivered_at
        FROM notices WHERE target = ? AND delivered_at IS NULL ORDER BY id""",
        (target,),
    )
    return tuple(
        Notice(
            id=row[0],
            target=row[1],
            text=row[2],
            bg_id=row[3],
            exit_code=row[4],
            out_path=row[5],
            created_at=row[6],
            delivered_at=row[7],
        )
        for row in rows
    )


def claim_notices(
    conn: sqlite3.Connection, *, target: str, at: str
) -> tuple[Notice, ...]:
    """Mark the target's undelivered notices delivered and return them once."""
    claimed: list[Notice] = []
    with transaction(conn):
        for notice in pending_notices(conn, target=target):
            cursor = conn.execute(
                """UPDATE notices SET delivered_at = ?
                WHERE id = ? AND delivered_at IS NULL""",
                (at, notice.id),
            )
            if cursor.rowcount:
                claimed.append(replace(notice, delivered_at=at))
    return tuple(claimed)


def max_event_id(conn: sqlite3.Connection) -> int:
    """Return the largest events id, or 0 without events."""
    return conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]


def session_started(conn: sqlite3.Connection, *, target: str, after_id: int) -> bool:
    """Return whether a session_start event of the target came after after_id."""
    return (
        conn.execute(
            "SELECT 1 FROM events WHERE kind = 'session_start' AND target = ? "
            "AND id > ? LIMIT 1",
            (target, after_id),
        ).fetchone()
        is not None
    )


def idle_stop_wait(conn: sqlite3.Connection, *, target: str) -> tuple[str, int] | None:
    """Return the session id and wait id of an idle Codex main, or None."""
    row = conn.execute(
        """WITH latest_session AS (
            SELECT id, session_id FROM events
            WHERE target = ? AND kind = 'session_start'
            ORDER BY id DESC LIMIT 1
        )
        SELECT e.session_id, e.id, e.kind, e.note, s.session_id
        FROM events AS e JOIN latest_session AS s ON e.id > s.id
        WHERE e.target = ? AND e.kind IN ('wait_start', 'wait_end')
        ORDER BY e.id DESC LIMIT 1""",
        (target, target),
    ).fetchone()
    if row is None:
        return None
    session_id, wait_id, kind, note, latest_session_id = row
    if (
        latest_session_id is not None
        and session_id == latest_session_id
        and kind == "wait_start"
        and note == "idle_stop"
    ):
        return session_id, wait_id
    return None


def wait_ended(
    conn: sqlite3.Connection, *, target: str, session_id: str, after_id: int
) -> bool:
    """Return whether the session's wait ended after after_id."""
    return (
        conn.execute(
            "SELECT 1 FROM events WHERE kind = 'wait_end' AND target = ? "
            "AND session_id = ? AND id > ? LIMIT 1",
            (target, session_id, after_id),
        ).fetchone()
        is not None
    )


def release_notices(conn: sqlite3.Connection, *, ids: Sequence[int], at: str) -> int:
    """Return notices claimed at this time to the queue."""
    with transaction(conn):
        cursor = conn.executemany(
            "UPDATE notices SET delivered_at = NULL WHERE id = ? AND delivered_at = ?",
            ((notice_id, at) for notice_id in ids),
        )
        return cursor.rowcount


def insert_daily_notice(
    conn: sqlite3.Connection, *, target: str, text: str, created_at: str
) -> int | None:
    """Insert a daily notice unless the target already has one with this text."""
    with transaction(conn):
        existing = conn.execute(
            "SELECT 1 FROM notices WHERE target = ? AND text = ? LIMIT 1",
            (target, text),
        ).fetchone()
        if existing is not None:
            return None
        return insert_notice(conn, target=target, text=text, created_at=created_at)
