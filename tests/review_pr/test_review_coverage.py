"""A PASS review must cover every changed safety-path file (ADR 0035)."""
# ruff: noqa: F811 - fixtures imported from test_runner are used as parameters

import itertools
import json
import sqlite3
from pathlib import Path

import pytest

from rota import gitops, results, review, store
from rota.config import Target, TargetPaths
from rota.models import Coverage, Lane, Review, Reviewer, TaskState, Verdict
from rota.review import (
    ReviewFlowError,
    changed_safety_files,
    missing_coverage,
    save_review,
)
from test_runner import (  # noqa: F401 - fixtures used by name
    TASK,
    add_task,
    conn,
    git,
    home,
    isolated_git,
    make_config,
    make_env,
    make_target,
    paths,
    repo,
    task_of,
    write,
)

MAIN_REF = "origin/main"


def reviewing_task(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    tmp_path: Path,
    *,
    lane: Lane = Lane.C,
    state: TaskState = TaskState.REVIEWING,
    timeout_sec: int = 60,
) -> Path:
    worktree = add_task(
        conn,
        repo,
        paths,
        tmp_path / "worktrees",
        lane=lane,
        state=state,
        timeout_sec=timeout_sec,
    )
    write(worktree / "src" / "feature.py", "VALUE = 'implemented'\n")
    git(worktree, "add", ".")
    git(worktree, "commit", "-qm", "implement")
    return worktree


FEATURE = "src/feature.py"
GUARD = "src/guard.py"
SAFETY = ("src/guard.py", "src/feature.py", "config/**")
BOTH = (FEATURE, GUARD)


@pytest.fixture
def worktree(
    conn: sqlite3.Connection, repo: Path, paths: TargetPaths, tmp_path: Path
) -> Path:
    """A reviewing task that changed two safety files and one other file."""
    path = reviewing_task(conn, repo, paths, tmp_path)
    write(path / GUARD)
    write(path / "src" / "plain.py")
    git(path, "add", ".")
    git(path, "commit", "-qm", "implement more")
    return path


def items(*covered: str) -> list[dict[str, str]]:
    return [{"path": path, "checked": "함수와 호출자"} for path in covered]


def review_text(*covered: str, block: bool = False) -> str:
    finding = {"severity": "P1", "path": FEATURE, "summary": "결함"}
    data: dict[str, object] = {
        "task_id": TASK,
        "reviewer": "claude-reviewer",
        "verdict": "BLOCK" if block else "PASS",
        "findings": [finding] if block else [],
    }
    if covered:
        data["coverage"] = items(*covered)
    return json.dumps(data, ensure_ascii=False)


def save(
    conn: sqlite3.Connection,
    paths: TargetPaths,
    home: Path,
    target: Target,
    text: str,
) -> TaskState:
    return save_review(
        conn,
        TASK,
        text,
        paths=paths,
        home=home,
        rota_home=home / ".rota",
        target=target,
        main_ref=MAIN_REF,
    )


# changed_safety_files


def test_changed_safety_files_are_sorted_and_only_safety_paths(
    conn: sqlite3.Connection, repo: Path, worktree: Path
) -> None:
    target = make_target(repo, safety_paths=SAFETY)
    assert changed_safety_files(task_of(conn), target, MAIN_REF) == BOTH


def test_the_base_commit_counts_before_the_test_commit(
    conn: sqlite3.Connection, repo: Path, worktree: Path
) -> None:
    target = make_target(repo, safety_paths=("tests/**",))
    assert changed_safety_files(task_of(conn), target, MAIN_REF) == ()
    store.update_task(conn, TASK, base_sha=git(worktree, "rev-parse", MAIN_REF))
    assert changed_safety_files(task_of(conn), target, MAIN_REF) == ("tests/test_x.py",)


def test_without_safety_paths_git_is_not_called(
    conn: sqlite3.Connection,
    repo: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*args: object) -> frozenset[str]:
        pytest.fail("git must not be called")

    monkeypatch.setattr(gitops, "task_changed_paths", unexpected)
    store.update_task(conn, TASK, worktree=str(worktree / "gone"))
    assert changed_safety_files(task_of(conn), make_target(repo), MAIN_REF) == ()


@pytest.mark.parametrize(
    "fields", [{"worktree": None}, {"worktree": "/nonexistent/wt"}, {"test_sha": None}]
)
def test_a_task_without_a_worktree_or_commit_is_refused(
    conn: sqlite3.Connection, repo: Path, worktree: Path, fields: dict[str, object]
) -> None:
    store.update_task(conn, TASK, **fields)
    target = make_target(repo, safety_paths=SAFETY)
    with pytest.raises(ReviewFlowError):
        changed_safety_files(task_of(conn), target, MAIN_REF)


def test_a_git_failure_is_a_refusal(
    conn: sqlite3.Connection, repo: Path, worktree: Path
) -> None:
    target = make_target(repo, safety_paths=SAFETY)
    with pytest.raises(ReviewFlowError):
        changed_safety_files(task_of(conn), target, "origin/missing")


# missing_coverage


def make_review(covered: tuple[str, ...], verdict: Verdict = Verdict.PASS) -> Review:
    return Review(
        task_id=TASK,
        reviewer=Reviewer.CLAUDE_REVIEWER,
        verdict=verdict,
        coverage=tuple(Coverage(path=path, checked="확인") for path in covered),
    )


def test_missing_coverage_is_exactly_the_uncovered_required_files() -> None:
    names = ("a.py", "b.py", "c/d.py")
    subsets = [
        subset
        for size in range(len(names) + 1)
        for subset in itertools.combinations(names, size)
    ]
    for required, covered in itertools.product(subsets, subsets):
        expected = tuple(sorted(set(required) - set(covered)))
        assert missing_coverage(make_review(covered), reversed(required)) == expected
        assert missing_coverage(make_review(covered, Verdict.BLOCK), required) == ()


def test_a_directory_or_a_glob_does_not_cover_a_file() -> None:
    report = make_review(("src", "src/", "src/**", "./src/guard.py"))
    assert missing_coverage(report, [GUARD]) == (GUARD,)


# save_review


@pytest.mark.parametrize("covered", [(), (FEATURE,), (GUARD,), ("src/plain.py",)])
def test_a_pass_that_misses_a_safety_file_changes_nothing(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
    covered: tuple[str, ...],
) -> None:
    write(paths.review_path(TASK), "old review")
    write(paths.triage_path(TASK), "old triage")
    target = make_target(repo, safety_paths=SAFETY)
    missing = ", ".join(sorted(set(BOTH) - set(covered)))
    with pytest.raises(ReviewFlowError) as caught:
        save(conn, paths, home, target, review_text(*covered))
    assert str(caught.value) == f"PASS review lacks coverage for: {missing}"
    assert task_of(conn).state is TaskState.REVIEWING
    assert paths.review_path(TASK).read_text(encoding="utf-8") == "old review"
    assert paths.triage_path(TASK).read_text(encoding="utf-8") == "old triage"


def test_a_pass_that_covers_every_safety_file_is_saved(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
) -> None:
    target = make_target(repo, safety_paths=SAFETY)
    text = review_text(GUARD, FEATURE, "src/plain.py")
    assert save(conn, paths, home, target, text) is TaskState.READY
    saved = results.load_review(paths.review_path(TASK), TASK)
    assert [item.path for item in saved.coverage] == [GUARD, FEATURE, "src/plain.py"]


def test_a_pass_without_safety_changes_needs_no_coverage(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
) -> None:
    target = make_target(repo, safety_paths=("config/**",))
    assert save(conn, paths, home, target, review_text()) is TaskState.READY


def test_a_block_is_not_checked(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*args: object) -> tuple[str, ...]:
        pytest.fail("a BLOCK must not be checked")

    monkeypatch.setattr(review, "changed_safety_files", unexpected)
    target = make_target(repo, safety_paths=SAFETY)
    text = review_text(block=True)
    assert save(conn, paths, home, target, text) is TaskState.JUDGING
