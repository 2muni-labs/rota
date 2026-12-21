"""A PASS review must cover every changed safety-path file (ADR 0035)."""
# ruff: noqa: F811 - fixtures imported from test_runner are used as parameters

import itertools
import json
import sqlite3
from pathlib import Path

import pytest

from rota import gitops, results, review, store
from rota.config import Target, TargetPaths
from rota.models import Coverage, Review, Reviewer, TaskState, Verdict
from rota.review import (
    ReviewFlowError,
    ReviewOutcome,
    ReviewRun,
    changed_safety_files,
    missing_coverage,
    review_prompt,
    run_codex_review,
    save_review,
)
from test_review_codex import reviewing_task
from test_runner import (  # noqa: F401 - fixtures used by name
    TASK,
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


# The Codex review


def codex(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    scenario: str,
    *,
    safety_paths: tuple[str, ...] = SAFETY,
    **extra: str,
) -> ReviewRun:
    return run_codex_review(
        conn,
        TASK,
        target=make_target(repo, safety_paths=safety_paths),
        config=make_config(),
        paths=paths,
        environ=make_env(home, scenario, **extra),
        model="gpt-6.1-sol",
        effort="high",
        home=home,
        rota_home=home / ".rota",
    )


def test_a_codex_pass_without_coverage_is_invalid(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
) -> None:
    result = codex(conn, repo, paths, home, "review_pass")
    assert (result.outcome, result.state) == (
        ReviewOutcome.INVALID,
        TaskState.REVIEWING,
    )
    assert task_of(conn).state is TaskState.REVIEWING
    assert not paths.review_path(TASK).exists()


def test_a_codex_pass_with_coverage_is_saved(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
) -> None:
    coverage = json.dumps(items(*BOTH))
    result = codex(conn, repo, paths, home, "review_cover", ROTA_FAKE_COVERAGE=coverage)
    assert (result.outcome, result.state) == (ReviewOutcome.SAVED, TaskState.READY)


def test_codex_is_told_the_changed_safety_files(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
    tmp_path: Path,
) -> None:
    args_file = tmp_path / "args.json"
    codex(conn, repo, paths, home, "review_args", ROTA_FAKE_ARGS_FILE=str(args_file))
    seen = json.loads(args_file.read_text(encoding="utf-8"))
    assert seen["stdin"] == review_prompt(
        TASK,
        spec_path=paths.tasks / f"{TASK}.md",
        diff_path=paths.reviews / f"{TASK}.diff",
        safety_files=BOTH,
    )


def test_codex_does_not_start_when_the_safety_files_are_unknown(
    conn: sqlite3.Connection,
    repo: Path,
    paths: TargetPaths,
    home: Path,
    worktree: Path,
    tmp_path: Path,
) -> None:
    store.update_task(conn, TASK, test_sha=None)
    args_file = tmp_path / "args.json"
    with pytest.raises(ReviewFlowError):
        codex(
            conn, repo, paths, home, "review_args", ROTA_FAKE_ARGS_FILE=str(args_file)
        )
    assert not args_file.exists()
    assert task_of(conn).state is TaskState.REVIEWING


def test_the_prompt_lists_each_safety_file_on_its_own_line() -> None:
    spec = Path("/", "o", "spec.md")
    diff = Path("/", "o", "x.diff")
    prompt = review_prompt(TASK, spec_path=spec, diff_path=diff, safety_files=BOTH)
    lines = [line.removeprefix("- ") for line in prompt.splitlines()]
    assert lines.count(FEATURE) == 1
    assert lines.count(GUARD) == 1
    for word in ('"coverage"', '"path"', '"checked"', "Korean", "PASS"):
        assert word in prompt
    assert "(none)" not in prompt
    assert prompt.isascii()


def test_the_prompt_says_when_no_safety_file_changed() -> None:
    spec = Path("/", "o", "spec.md")
    diff = Path("/", "o", "x.diff")
    prompt = review_prompt(TASK, spec_path=spec, diff_path=diff, safety_files=())
    assert "(none)" in prompt
    assert '"coverage"' in prompt
