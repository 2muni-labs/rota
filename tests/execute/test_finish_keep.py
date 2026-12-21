"""A retried end of a run keeps the result that was already decided."""
# ruff: noqa: F811 - fixtures imported from test_runner are used as parameters

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rota import proxy, runner, store
from rota.config import TargetPaths
from rota.models import FailureReason, Outcome, TaskState
from rota.results import load_result
from test_runner import (  # noqa: F401 - fixtures used by name
    TASK,
    add_task,
    conn,
    events_of,
    home,
    isolated_git,
    paths,
    repo,
    run,
    run_of,
    task_of,
    worktree,
)

ERROR = sqlite3.OperationalError("disk I/O error")


def fail_first(
    monkeypatch: pytest.MonkeyPatch, name: str, error: BaseException
) -> list[int]:
    """Fail the first recording through store.<name>; let later ones through."""
    real: Callable[..., None] = getattr(store, name)
    calls: list[int] = []

    def wrapped(*args: object, **options: object) -> None:
        if name == "transition" and args[3] is not TaskState.JUDGING:
            real(*args, **options)
            return
        calls.append(1)
        if len(calls) == 1:
            raise error
        real(*args, **options)

    monkeypatch.setattr(store, name, wrapped)
    return calls


@pytest.mark.parametrize("name", ["finish_run", "transition"])
@pytest.mark.parametrize("error", [ERROR, KeyboardInterrupt()])
def test_a_done_result_survives_a_failed_recording(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    error: BaseException,
) -> None:
    calls = fail_first(monkeypatch, name, error)
    with pytest.raises(type(error)) as caught:
        run(conn, repo, paths, home, "success")
    assert caught.value is error
    assert len(calls) == 2
    row = run_of(conn)
    assert (row.outcome, row.failure_reason) == (Outcome.DONE, None)
    assert row.exit_code == 0
    assert load_result(paths.results / f"{TASK}.json", TASK).status is Outcome.DONE
    assert task_of(conn).state is TaskState.JUDGING
    assert events_of(conn)[-1] == ("running", "judging")


def test_a_timeout_survives_a_failed_recording(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner, "TERM_GRACE_SEC", 2)
    add_task(conn, repo, paths, tmp_path / "worktrees", timeout_sec=1)
    fail_first(monkeypatch, "finish_run", ERROR)
    with pytest.raises(sqlite3.OperationalError):
        run(conn, repo, paths, home, "timeout")
    assert run_of(conn).failure_reason is FailureReason.TIMEOUT
    result = load_result(paths.results / f"{TASK}.json", TASK)
    assert result.failure_reason is FailureReason.TIMEOUT


def test_a_kill_requested_before_the_retry_records_an_abort(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fail_first(monkeypatch, "finish_run", ERROR)
    real = runner._reject_report

    def request(source: Path, rejected: Path) -> None:
        real(source, rejected)
        run_id = conn.execute("SELECT max(run_id) FROM runs").fetchone()[0]
        assert store.request_kill(conn, run_id, at=datetime.now(UTC).isoformat())

    monkeypatch.setattr(runner, "_reject_report", request)
    with pytest.raises(sqlite3.OperationalError):
        run(conn, repo, paths, home, "success")
    assert run_of(conn).failure_reason is FailureReason.ABORTED
    result = load_result(paths.results / f"{TASK}.json", TASK)
    assert result.failure_reason is FailureReason.ABORTED
    assert task_of(conn).state is TaskState.JUDGING


def test_the_denial_note_is_added_once(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(proxy.AllowlistProxy, "denials", lambda self: ["denied"])
    fail_first(monkeypatch, "finish_run", ERROR)
    with pytest.raises(sqlite3.OperationalError):
        run(conn, repo, paths, home, "success")
    result = load_result(paths.results / f"{TASK}.json", TASK)
    assert result.status is Outcome.DONE
    notes = [note for note in result.unresolved if "프록시가 연결" in note]
    assert len(notes) == 1


def test_a_second_failure_is_not_retried_again(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def fail(*args: object, **options: object) -> None:
        calls.append(1)
        raise sqlite3.OperationalError(f"failure {len(calls)}")

    monkeypatch.setattr(store, "finish_run", fail)
    with pytest.raises(sqlite3.OperationalError, match="failure 1") as caught:
        run(conn, repo, paths, home, "success")
    assert "failure 2" in "\n".join(caught.value.__notes__)
    assert len(calls) == 2
    assert run_of(conn).ended_at is None
    assert task_of(conn).state is TaskState.RUNNING
