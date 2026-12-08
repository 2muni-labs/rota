"""One-shot runtime migration for the Rota rename (ADR 0043, #782)."""

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

from rota import store
from rota.models import Grade, Lane, Task, TaskState
from rota.runtime_migration import (
    EXIT_CODES,
    MigrationReport,
    migrate_runtime,
)

OLD = "orchestrator"
NEW = "rota"
OLD_REPO = "2muni-labs/orchestrator"
NEW_REPO = "2muni-labs/rota"
OTHER = "sample"
OTHER_REPO = "2muni-labs/orch-sample"
OLD_URL = f"https://github.com/{OLD_REPO}"
NEW_URL = f"https://github.com/{NEW_REPO}"
OTHER_URL = f"https://github.com/{OTHER_REPO}"
PROJECT_URL = "https://github.com/orgs/2muni-labs/projects/14"
AT = "2026-12-04T00:00:00+00:00"

TARGET_TABLES = (
    "tasks",
    "locks",
    "events",
    "doctor_checks",
    "tracking_targets",
    "tracking_projects",
    "tracking_records",
    "tracking_tasks",
    "tracking_aliases",
    "tracking_state",
    "tracking_runs",
)


@dataclass
class World:
    source: Path
    destination: Path
    outside: Path


def add_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    target: str,
    state: TaskState = TaskState.CLOSED,
    worktree: str | None = None,
    pr_url: str | None = None,
) -> None:
    store.insert_task(
        conn,
        Task(
            id=task_id,
            target=target,
            title="T",
            grade=Grade.L2,
            lane=Lane.B,
            model="m",
            state=state,
            timeout_sec=60,
            created_at=AT,
            updated_at=AT,
        ),
    )
    conn.execute(
        "UPDATE tasks SET worktree = ?, pr_url = ? WHERE id = ?",
        (worktree, pr_url, task_id),
    )


def add_tracking(
    conn: sqlite3.Connection, target: str, repo: str, url: str, prefix: str
) -> None:
    conn.execute("INSERT INTO tracking_targets VALUES (?, ?, ?)", (target, repo, AT))
    conn.execute(
        "INSERT INTO tracking_projects VALUES (?, ?, ?, ?)",
        (target, "G1", "group", PROJECT_URL),
    )
    conn.execute(
        """INSERT INTO tracking_records
        (target, record_id, title, kind, completion_owner, project_key,
         issue_url, branch, pr_url, accepted_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            target,
            f"{prefix}-rec",
            f"title mentions {OLD_REPO}",
            "harness",
            "harness",
            "G1",
            f"{url}/issues/1",
            "task/x",
            f"{url}/pull/2",
            None,
        ),
    )
    conn.execute(
        "INSERT INTO tracking_tasks VALUES (?, ?, ?)",
        (target, f"{prefix}-task", f"{prefix}-rec"),
    )
    conn.execute(
        "INSERT INTO tracking_aliases VALUES (?, ?, ?)",
        (target, f"{prefix}-alias", f"{prefix}-rec"),
    )
    verified = {
        "issue_state": "closed",
        "pr_url": f"{url}/pull/2",
        "reason": "completed",
        "status": "Done",
        "task_id": f"{prefix}-task",
    }
    conn.execute(
        """INSERT INTO tracking_state
        (target, record_id, verified, verified_at, failures, last_error)
        VALUES (?, ?, ?, ?, 0, NULL)""",
        (
            target,
            f"{prefix}-rec",
            json.dumps(verified, sort_keys=True, ensure_ascii=False),
            AT,
        ),
    )
    conn.execute(
        "INSERT INTO tracking_runs (target, last_at) VALUES (?, ?)", (target, AT)
    )
    conn.execute(
        """INSERT INTO doctor_checks (target, item, level, detail, at)
        VALUES (?, ?, ?, ?, ?)""",
        (target, "track_sync", "ok", None, AT),
    )


def build_source(home: Path, outside: Path) -> None:
    home.mkdir(parents=True)
    conn = store.connect(home / "state.db")
    try:
        with store.transaction(conn):
            old_root = home / OLD
            add_task(
                conn,
                "t-old",
                target=OLD,
                worktree=str(old_root / "worktrees" / "t-old"),
                pr_url=f"{OLD_URL}/pull/5",
            )
            add_task(
                conn,
                "t-other",
                target=OTHER,
                worktree=str(home / OTHER / "worktrees" / "t-other"),
                pr_url=f"{OTHER_URL}/pull/6",
            )
            conn.execute(
                "INSERT INTO locks (target, path_glob, task_id) VALUES (?, ?, ?)",
                (OLD, "src/x.py", "t-old"),
            )
            conn.execute(
                "INSERT INTO events (task_id, from_state, to_state, actor, note, at,"
                " kind, session_id, target) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (None, None, None, "main", None, AT, "session_start", "s1", OLD),
            )
            add_tracking(conn, OLD, OLD_REPO, OLD_URL, "old")
            add_tracking(conn, OTHER, OTHER_REPO, OTHER_URL, "other")
    finally:
        conn.close()

    old_root = home / OLD
    for sub in ("tasks", "worktrees/leftover", "fulltest", "plans"):
        (old_root / sub).mkdir(parents=True)
    (old_root / "fulltest" / "lock").write_text("", encoding="utf-8")
    (old_root / ".rota-target.toml").write_text(
        f'github = "{OLD_REPO}"\n', encoding="utf-8"
    )
    (old_root / "tasks" / "t-old.md").write_text(
        f'+++\nid = "t-old"\ntarget = "{OLD}"\ntitle = "T"\n+++\n\n'
        f'본문은 target = "{OLD}" 문장을 그대로 둡니다.\n',
        encoding="utf-8",
    )
    tracking = {
        "schema_version": 1,
        "target": OLD,
        "repository": OLD_REPO,
        "projects": {"G1": {"title": "group", "url": PROJECT_URL}},
        "records": {
            "old-rec": {
                "title": f"title mentions {OLD_REPO}",
                "issue_url": f"{OLD_URL}/issues/1",
                "pr_url": f"{OLD_URL}/pull/2",
                "project_key": "G1",
            },
            "ext-rec": {
                "title": "x",
                "issue_url": f"{OTHER_URL}/issues/9",
                "project_key": "G1",
            },
        },
        "tasks": {"old-task": {"record_id": "old-rec"}},
    }
    (old_root / "github-tracking.json").write_text(
        json.dumps(tracking, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    other_root = home / OTHER
    (other_root / "tasks").mkdir(parents=True)
    (other_root / ".rota-target.toml").write_text(
        f'github = "{OTHER_REPO}"\n', encoding="utf-8"
    )

    (home / "notify.json").write_text(
        json.dumps(
            {
                f"{OLD}|needs_review|t-old": AT,
                f"{OTHER}|needs_review|t-other": AT,
                "quota": AT,
            }
        ),
        encoding="utf-8",
    )
    install = home / "agent-mise" / "installs" / "codex" / "1.0" / "bin"
    install.mkdir(parents=True)
    (install / "codex").write_text("#!/bin/sh\n", encoding="utf-8")
    (home / "agents.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "codex": {
                    "current": {"version": "1.0", "path": str(install / "codex")},
                    "previous": {"version": "0.9", "path": "/opt/codex"},
                },
            }
        ),
        encoding="utf-8",
    )
    (home / "bin").mkdir()
    (home / "bin" / "codex").symlink_to(install / "codex")
    outside.mkdir()
    (outside / "tool").write_text("", encoding="utf-8")
    (home / "bin" / "tool").symlink_to(outside / "tool")
    (home / "bin" / "relative").symlink_to("codex")
    (home / "bin" / "dotdot").symlink_to(f"{home}/../outside/tool")
    (home / "agent-mise" / "current").symlink_to(
        home / "agent-mise" / "installs" / "codex" / "1.0"
    )
    (old_root / "worktrees" / "leftover" / "link").symlink_to(home / "bin")


@pytest.fixture
def world(tmp_path: Path) -> World:
    source = tmp_path / ".orch"
    outside = tmp_path / "outside"
    build_source(source, outside)
    return World(source=source, destination=tmp_path / ".rota", outside=outside)


def run(world: World, **overrides: object) -> MigrationReport:
    kwargs: dict[str, object] = {
        "source": world.source,
        "destination": world.destination,
        "old_target": OLD,
        "new_target": NEW,
        "old_repository": OLD_REPO,
        "new_repository": NEW_REPO,
    }
    kwargs.update(overrides)
    return migrate_runtime(**kwargs)  # type: ignore[arg-type]


def rows(db: Path, sql: str, *args: object) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def target_counts(db: Path, target: str) -> dict[str, int]:
    return {
        table: rows(db, f"SELECT COUNT(*) FROM {table} WHERE target = ?", target)[0][0]
        for table in TARGET_TABLES
    }


def snapshot(home: Path) -> dict[str, object]:
    files = {}
    for path in sorted(home.rglob("*")):
        rel = str(path.relative_to(home))
        if rel == "backups" or rel.startswith("backups/"):
            continue
        if path.is_symlink():
            files[rel] = ("link", os.readlink(path))
        elif path.is_file() and not rel.startswith("state.db"):
            files[rel] = ("file", path.read_bytes())
        elif path.is_dir():
            files[rel] = ("dir", None)
    db = home / "state.db"
    dump = "\n".join(sqlite3.connect(db).iterdump())
    return {"files": files, "db": dump}


def test_exit_codes_match_the_outcomes() -> None:
    assert EXIT_CODES == {"migrated": 0, "refused": 20, "failed": 70}


def test_migrates_the_home_target_and_repository(world: World) -> None:
    before = target_counts(world.source / "state.db", OLD)
    report = run(world)

    assert report.outcome == "migrated", report
    assert report.error is None
    assert not world.source.exists()
    new_root = world.destination / NEW
    assert new_root.is_dir()
    assert not (world.destination / OLD).exists()
    assert (world.destination / OTHER).is_dir()

    db = world.destination / "state.db"
    assert target_counts(db, OLD) == dict.fromkeys(TARGET_TABLES, 0)
    assert target_counts(db, NEW) == before
    assert report.rows == {k: v for k, v in before.items() if v}
    assert rows(db, "PRAGMA foreign_key_check") == []

    assert rows(db, "SELECT worktree, pr_url FROM tasks WHERE id = 't-old'") == [
        (str(new_root / "worktrees" / "t-old"), f"{NEW_URL}/pull/5")
    ]
    assert rows(db, "SELECT worktree, pr_url FROM tasks WHERE id = 't-other'") == [
        (
            str(world.destination / OTHER / "worktrees" / "t-other"),
            f"{OTHER_URL}/pull/6",
        )
    ]
    assert rows(db, "SELECT repository FROM tracking_targets ORDER BY target") == [
        (NEW_REPO,),
        (OTHER_REPO,),
    ]
    assert rows(db, "SELECT url FROM tracking_projects WHERE target = ?", NEW) == [
        (PROJECT_URL,)
    ]
    assert rows(
        db,
        "SELECT title, issue_url, pr_url FROM tracking_records WHERE target = ?",
        NEW,
    ) == [(f"title mentions {OLD_REPO}", f"{NEW_URL}/issues/1", f"{NEW_URL}/pull/2")]
    assert rows(
        db, "SELECT issue_url, pr_url FROM tracking_records WHERE target = ?", OTHER
    ) == [(f"{OTHER_URL}/issues/1", f"{OTHER_URL}/pull/2")]
    (verified,) = rows(db, "SELECT verified FROM tracking_state WHERE target = ?", NEW)[
        0
    ]
    assert json.loads(verified) == {
        "issue_state": "closed",
        "pr_url": f"{NEW_URL}/pull/2",
        "reason": "completed",
        "status": "Done",
        "task_id": "old-task",
    }
    (other_verified,) = rows(
        db, "SELECT verified FROM tracking_state WHERE target = ?", OTHER
    )[0]
    assert json.loads(other_verified)["pr_url"] == f"{OTHER_URL}/pull/2"


def test_keeps_a_backup_of_the_old_database(world: World) -> None:
    original = "\n".join(sqlite3.connect(world.source / "state.db").iterdump())
    report = run(world)

    assert report.outcome == "migrated", report
    assert report.backup is not None
    backup = Path(report.backup)
    assert backup.is_file()
    assert backup.is_relative_to(world.destination / "backups")
    assert backup.stat().st_mode & 0o777 == 0o600
    assert "\n".join(sqlite3.connect(backup).iterdump()) == original


def test_rewrites_the_runtime_input_files(world: World) -> None:
    report = run(world)
    assert report.outcome == "migrated", report
    dest = world.destination
    new_root = dest / NEW

    assert (new_root / ".rota-target.toml").read_text(encoding="utf-8") == (
        f'github = "{NEW_REPO}"\n'
    )
    assert (dest / OTHER / ".rota-target.toml").read_text(encoding="utf-8") == (
        f'github = "{OTHER_REPO}"\n'
    )
    assert (new_root / "tasks" / "t-old.md").read_text(encoding="utf-8") == (
        f'+++\nid = "t-old"\ntarget = "{NEW}"\ntitle = "T"\n+++\n\n'
        f'본문은 target = "{OLD}" 문장을 그대로 둡니다.\n'
    )

    tracking = json.loads((new_root / "github-tracking.json").read_text("utf-8"))
    assert tracking["target"] == NEW
    assert tracking["repository"] == NEW_REPO
    assert tracking["projects"]["G1"]["url"] == PROJECT_URL
    assert tracking["records"]["old-rec"] == {
        "title": f"title mentions {OLD_REPO}",
        "issue_url": f"{NEW_URL}/issues/1",
        "pr_url": f"{NEW_URL}/pull/2",
        "project_key": "G1",
    }
    assert tracking["records"]["ext-rec"]["issue_url"] == f"{OTHER_URL}/issues/9"
    assert tracking["tasks"] == {"old-task": {"record_id": "old-rec"}}

    # notify.json of the retired notifications is moved as it is (ADR 0051).
    assert json.loads((dest / "notify.json").read_text("utf-8")) == {
        f"{OLD}|needs_review|t-old": AT,
        f"{OTHER}|needs_review|t-other": AT,
        "quota": AT,
    }
    install = dest / "agent-mise" / "installs" / "codex" / "1.0" / "bin" / "codex"
    agents = json.loads((dest / "agents.json").read_text("utf-8"))
    assert agents["codex"]["current"]["path"] == str(install)
    assert agents["codex"]["previous"]["path"] == "/opt/codex"

    assert os.readlink(dest / "bin" / "codex") == str(install)
    assert os.readlink(dest / "bin" / "tool") == str(world.outside / "tool")
    assert os.readlink(dest / "bin" / "relative") == "codex"
    assert os.readlink(dest / "bin" / "dotdot") == f"{world.source}/../outside/tool"
    assert os.readlink(dest / "agent-mise" / "current") == str(
        dest / "agent-mise" / "installs" / "codex" / "1.0"
    )
    assert os.readlink(new_root / "worktrees" / "leftover" / "link") == str(
        world.source / "bin"
    )
    assert report.links == 2

    assert set(report.files) == {
        f"{NEW}/.rota-target.toml",
        f"{NEW}/tasks/t-old.md",
        f"{NEW}/github-tracking.json",
        "agents.json",
    }
    assert report.worktrees_left == [str(new_root / "worktrees" / "leftover")]


def test_rewritten_json_files_keep_their_mode(world: World) -> None:
    (world.source / "agents.json").chmod(0o600)
    tracking = world.source / OLD / "github-tracking.json"
    tracking.chmod(0o640)
    assert run(world).outcome == "migrated"
    assert (world.destination / "agents.json").stat().st_mode & 0o777 == 0o600
    moved = world.destination / NEW / "github-tracking.json"
    assert moved.stat().st_mode & 0o777 == 0o640


def _open_task(world: World) -> None:
    conn = store.connect(world.source / "state.db")
    try:
        with store.transaction(conn):
            add_task(conn, "t-open", target=OTHER, state=TaskState.PR_OPEN)
    finally:
        conn.close()


def _destination_exists(world: World) -> None:
    world.destination.mkdir()


def _destination_broken_link(world: World) -> None:
    world.destination.symlink_to(world.destination.parent / "missing")


def _new_target_used(world: World) -> None:
    conn = store.connect(world.source / "state.db")
    try:
        with store.transaction(conn):
            add_task(conn, "t-new", target=NEW)
    finally:
        conn.close()


def _new_target_dir_case(world: World) -> None:
    (world.source / NEW.upper()).mkdir()


def _fulltest_worktree(world: World) -> None:
    (world.source / OLD / "fulltest" / "wt-20261204T000000Z").mkdir()


def _no_op(world: World) -> None:
    return None


def _broken_tracking(world: World) -> None:
    (world.source / OLD / "github-tracking.json").write_text("{", encoding="utf-8")


def _tracking_records_not_object(world: World) -> None:
    path = world.source / OLD / "github-tracking.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["records"] = []
    path.write_text(json.dumps(data), encoding="utf-8")


def _broken_agents(world: World) -> None:
    (world.source / "agents.json").write_text("nope", encoding="utf-8")


@pytest.mark.parametrize(
    ("prepare", "overrides"),
    [
        pytest.param(_destination_exists, {}, id="destination-exists"),
        pytest.param(_destination_broken_link, {}, id="destination-broken-link"),
        pytest.param(_open_task, {}, id="task-not-terminal-in-any-target"),
        pytest.param(_new_target_used, {}, id="new-target-in-db"),
        pytest.param(_new_target_dir_case, {}, id="new-target-dir-case"),
        pytest.param(_fulltest_worktree, {}, id="fulltest-worktree"),
        pytest.param(_no_op, {"old_target": "missing"}, id="old-target-missing"),
        pytest.param(
            _no_op, {"old_repository": "2muni-labs/other"}, id="repository-mismatch"
        ),
        pytest.param(_no_op, {"new_repository": "someone/rota"}, id="owner-change"),
        pytest.param(_no_op, {"new_target": "bad/name"}, id="invalid-new-target"),
        pytest.param(_no_op, {"new_target": OLD}, id="same-target"),
        pytest.param(_broken_tracking, {}, id="tracking-not-json"),
        pytest.param(
            _tracking_records_not_object, {}, id="tracking-records-not-object"
        ),
        pytest.param(_broken_agents, {}, id="agents-not-json"),
    ],
)
def test_refuses_before_changing_anything(
    world: World, prepare, overrides: dict[str, object]
) -> None:
    prepare(world)
    before = snapshot(world.source)
    destination_before = (
        os.readlink(world.destination) if world.destination.is_symlink() else None
    )
    existed = world.destination.exists() or world.destination.is_symlink()

    report = run(world, **overrides)

    assert report.outcome == "refused", report
    assert report.error
    assert report.backup is None
    assert not (world.source / "backups").exists()
    assert snapshot(world.source) == before
    if existed:
        if destination_before is not None:
            assert os.readlink(world.destination) == destination_before
        else:
            assert list(world.destination.iterdir()) == []
    else:
        assert not world.destination.exists()


def test_refuses_a_destination_inside_the_source(world: World) -> None:
    before = snapshot(world.source)
    report = run(world, destination=world.source / "nested")
    assert report.outcome == "refused", report
    assert snapshot(world.source) == before


def test_refuses_a_relative_destination(world: World) -> None:
    before = snapshot(world.source)
    report = run(world, destination=Path("relative/.rota"))
    assert report.outcome == "refused", report
    assert snapshot(world.source) == before


def test_a_database_failure_restores_the_source(world: World) -> None:
    conn = sqlite3.connect(world.source / "state.db")
    try:
        conn.execute(
            """CREATE TRIGGER refuse_update BEFORE UPDATE ON tracking_runs
            BEGIN SELECT RAISE(ABORT, 'refused by test'); END"""
        )
        conn.commit()
    finally:
        conn.close()
    before = snapshot(world.source)

    report = run(world)

    assert report.outcome == "failed", report
    assert report.error
    assert not world.destination.exists()
    assert report.backup is not None
    assert Path(report.backup).is_relative_to(world.source / "backups")
    after = snapshot(world.source)
    assert after["db"] == before["db"]
    assert after["files"] == before["files"]


def test_a_foreign_key_violation_restores_the_source(world: World) -> None:
    conn = sqlite3.connect(world.source / "state.db")
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO tracking_aliases VALUES (?, ?, ?)",
            (OLD, "dangling", "no-such-record"),
        )
        conn.commit()
    finally:
        conn.close()
    before = snapshot(world.source)

    report = run(world)

    assert report.outcome == "failed", report
    assert report.error
    assert not world.destination.exists()
    after = snapshot(world.source)
    assert after["db"] == before["db"]
    assert after["files"] == before["files"]


def test_a_broken_notify_state_is_moved_without_being_read(world: World) -> None:
    (world.source / "notify.json").write_text("[", encoding="utf-8")
    report = run(world)
    assert report.outcome == "migrated", report
    assert "notify.json" not in report.files
    assert (world.destination / "notify.json").read_text("utf-8") == "["
