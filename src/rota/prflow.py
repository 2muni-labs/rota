"""rota pr, update and close: the flow around a task's pull request."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from rota import gate, github, gitops, results, store
from rota.config import Target
from rota.gate import GateReport
from rota.models import Gate, Grade, TaskState, Verdict
from rota.render import build_body, review_packet
from rota.review import (
    OVERRIDE_LABEL,
    ReviewFlowError,
    check_triage,
    load_triage,
)
from rota.taskfile import TaskSpec

INTEGRATION_FAILED = "Integration check failed against the latest main. Do not merge."


class PullRequestFlowError(Exception):
    """A pull request step cannot proceed."""


@dataclass(frozen=True, slots=True, kw_only=True)
class PullRequestReport:
    """How rota pr ended."""

    state: TaskState
    pr_url: str | None = None
    conflicts: tuple[str, ...] = ()
    detail: str | None = None
    user_check: bool = False
    adopted: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class UpdateReport:
    """How rota update ended. Gates are None when the merge conflicted.

    pushed_sha is the merge commit that was pushed, or None when nothing was pushed.
    """

    state: TaskState
    conflicts: tuple[str, ...] = ()
    gates: GateReport | None = None
    pushed_sha: str | None = None


def user_check(
    changed: Iterable[str],
    safety_paths: Iterable[str],
    *,
    overridden: bool,
    same_provider_high: bool = False,
) -> bool:
    """Return True if the pull request needs the user's own check."""
    if overridden or same_provider_high:
        return True
    safety = tuple(s.removesuffix("/**").removesuffix("/") for s in safety_paths)
    return any(
        gate.glob_matches(path, entry) or gate.glob_matches(path, entry + "/**")
        for path in changed
        for entry in safety
    )


def _tests_section(conn: sqlite3.Connection, task_id: str, attempt: int) -> str:
    """Render the latest applicable selection for this attempt's PR body."""
    record = store.suite_run(conn, task_id, attempt, Gate.G2_PRE_PR)
    if record is None:
        record = store.suite_run(conn, task_id, attempt, Gate.G2)
    if record is None:
        return ""
    run = "full run" if record.full else f"selected run ({', '.join(record.groups)})"
    lines = ["## Tests", "", f"- {record.gate}: {run}"]
    lines.extend(f"  - {reason}" for reason in record.reasons)
    return "\n\n" + "\n".join(lines)


def _run_setup(target: Target, worktree: Path, log_path: Path) -> str | None:
    code = gate.run_command(target.setup_command, worktree, log_path, sandbox=False)
    if code is None:
        return "setup 실패: 시간 초과"
    if code != 0:
        return f"setup 실패: 종료 코드 {code}"
    return None


def open_pull_request(
    conn: sqlite3.Connection,
    spec: TaskSpec,
    target: Target,
    *,
    token: str,
    log_path: Path,
    review_path: Path,
    triage_path: Path,
    home: Path,
    rota_home: Path,
    resolution: str | None = None,
    timeout_sec: int | None = None,
) -> PullRequestReport:
    """Rebase, test and push a task, then open or update its pull request."""
    task = store.get_task(conn, spec.id)
    if task is None:
        raise PullRequestFlowError(f"Task not found: {spec.id}")
    if task.state not in (TaskState.READY, TaskState.CONFLICT, TaskState.PR_OPEN):
        raise PullRequestFlowError(
            f"Task must be ready, conflict or pr_open: {spec.id}"
        )
    if not task.worktree or not task.test_sha:
        raise PullRequestFlowError(f"Task needs a worktree and test commit: {spec.id}")

    fixing = task.state == TaskState.PR_OPEN
    if fixing:
        if not resolution:
            raise PullRequestFlowError(f"Task needs a resolution: {spec.id}")
        if not task.pushed_sha or not task.pr_url:
            raise PullRequestFlowError(
                f"Task needs a pushed commit and PR URL: {spec.id}"
            )
        if gitops.rev_parse(Path(task.worktree), "HEAD") == task.pushed_sha:
            raise PullRequestFlowError(f"Task needs a new commit: {spec.id}")

    new_attempt = task.state == TaskState.READY and task.pr_url is not None
    review = None
    if review_path.exists():
        try:
            review = results.load_review(review_path, spec.id)
        except results.ReportError:
            raise PullRequestFlowError(f"Invalid review: {spec.id}") from None
    elif gate.review_required(task.grade, flag=spec.review):
        raise PullRequestFlowError(f"Task needs a saved review: {spec.id}")

    triage = None
    if review is not None and review.verdict is Verdict.BLOCK:
        try:
            triage = load_triage(triage_path)
            check_triage(conn, triage, review, task)
        except ReviewFlowError as exc:
            raise PullRequestFlowError(f"Invalid triage: {spec.id}") from exc
        if (not task.pr_url or new_attempt) and not github.label_exists(
            github=target.github, name=OVERRIDE_LABEL, token=token
        ):
            raise PullRequestFlowError(f"Repository needs label: {OVERRIDE_LABEL}")

    worktree = Path(task.worktree)
    main_ref = f"origin/{target.default_branch}"
    branch = f"task/{spec.id}"
    gitops.fetch(worktree)
    rebased = gitops.rebase(worktree, main_ref)
    if not rebased.ok:
        if task.state in (TaskState.READY, TaskState.PR_OPEN):
            store.transition(
                conn, spec.id, task.state, TaskState.CONFLICT, actor="rota"
            )
        return PullRequestReport(state=TaskState.CONFLICT, conflicts=rebased.conflicts)

    base = gitops.rev_parse(worktree, main_ref)
    if spec.tests == "none":
        test_sha = base
    else:
        commits = gitops.commits_since(worktree, main_ref)
        if not commits:
            raise PullRequestFlowError(
                f"Task has no test commit after rebase: {spec.id}"
            )
        test_sha = commits[0]
    store.update_task(conn, spec.id, base_sha=base, test_sha=test_sha)

    head = gitops.rev_parse(worktree, "HEAD")
    skipped = task.gated_sha is not None and head == task.gated_sha
    detail = None if skipped else _run_setup(target, worktree, log_path)
    if not skipped and detail is None:
        changed = gitops.task_changed_paths(worktree, base, main_ref)
        plan = gate.plan_tests(target, task.grade, worktree, changed)
        offset = log_path.stat().st_size if log_path.exists() else 0
        detail = gate.run_tests(
            spec, target, worktree, log_path, plan=plan, timeout_sec=timeout_sec
        )
        failures = ()
        if log_path.exists():
            with log_path.open("rb") as log:
                log.seek(offset)
                failures = gate.failed_tests(
                    log.read().decode("utf-8", errors="replace")
                )
        store.record_suite_run(
            conn,
            spec.id,
            task.attempt,
            Gate.G2_PRE_PR,
            full=plan.full,
            groups=plan.groups,
            reasons=plan.reasons,
            failed_tests=failures,
        )
        if gitops.rev_parse(worktree, "HEAD") != head:
            detail = "G2 실행 중 커밋이 생겼습니다"
        if detail is None:
            store.update_task(conn, spec.id, gated_sha=head)
    store.record_gate_result(
        conn,
        spec.id,
        task.attempt,
        Gate.G2_PRE_PR,
        passed=detail is None,
        detail="skipped" if skipped else detail,
    )
    if not skipped:
        gitops.reset_to(worktree, head)
    if detail is not None:
        if fixing:
            raise PullRequestFlowError(f"Pre-PR G2 failed: {detail}")
        store.transition(conn, spec.id, task.state, TaskState.JUDGING, actor="rota")
        return PullRequestReport(state=TaskState.JUDGING, detail=detail)

    if fixing:
        for name in ("changes-requested", "verify-light", "verify-deep"):
            github.remove_label(url=task.pr_url, name=name, token=token)
    if task.pushed_sha:
        gitops.update_task_branch(worktree, spec.id, task.pushed_sha)
    else:
        gitops.push_task_branch(worktree, branch)
    store.update_task(conn, spec.id, pushed_sha=head)

    changed = gitops.changed_paths(worktree, main_ref)
    same_provider = review is not None and review.same_provider
    same_provider_high = same_provider and task.grade in (Grade.L3, Grade.L3R)
    needs_user_check = user_check(
        changed,
        target.safety_paths,
        overridden=False,
        same_provider_high=same_provider_high,
    )
    same_provider_user_check = same_provider and needs_user_check
    adopted = False
    if not task.pr_url or new_attempt:
        gate_results = store.gate_results(conn, spec.id, task.attempt)
    if task.pr_url:
        if new_attempt:
            if triage is not None:
                github.add_label(url=task.pr_url, name=OVERRIDE_LABEL, token=token)
            first_line = (
                resolution
                if resolution is not None
                else f"Updated after attempt {task.attempt}."
            )
            body = (
                first_line
                + "\n\n"
                + build_body(
                    task,
                    changed=changed,
                    gates=gate_results,
                    review=review,
                    triage=triage,
                    packet=review_packet(
                        task,
                        body=spec.body,
                        modify=spec.modify,
                        gates=gate_results,
                        review=review,
                        same_provider_user_check=same_provider_user_check,
                    ),
                )
            )
            body += _tests_section(conn, spec.id, task.attempt)
        else:
            body = (
                resolution
                if resolution is not None
                else "Updated after resolving conflicts."
            )
        github.comment_on_pull_request(
            url=task.pr_url,
            body=f"{body}\n\nCommit: `{head}`",
            token=token,
            home=home,
            rota_home=rota_home,
        )
        url = task.pr_url
    else:
        body = build_body(
            task,
            changed=changed,
            gates=gate_results,
            review=review,
            triage=triage,
            packet=review_packet(
                task,
                body=spec.body,
                modify=spec.modify,
                gates=gate_results,
                review=review,
                same_provider_user_check=same_provider_user_check,
            ),
        )
        body += _tests_section(conn, spec.id, task.attempt)
        url = github.find_open_pull_request(
            github=target.github,
            head=branch,
            base=target.default_branch,
            token=token,
        )
        if url is None:
            url = github.create_pull_request(
                github=target.github,
                head=branch,
                base=target.default_branch,
                title=task.title,
                body=body,
                token=token,
                home=home,
                rota_home=rota_home,
                labels=(OVERRIDE_LABEL,) if triage is not None else (),
            )
        else:
            github.edit_pull_request_body(
                url=url, body=body, token=token, home=home, rota_home=rota_home
            )
            if triage is not None:
                github.add_label(url=url, name=OVERRIDE_LABEL, token=token)
            adopted = True

    with store.transaction(conn):
        store.update_task(conn, spec.id, pr_url=url)
        if not fixing:
            store.transition(conn, spec.id, task.state, TaskState.PR_OPEN, actor="rota")
    return PullRequestReport(
        state=TaskState.PR_OPEN,
        pr_url=url,
        user_check=needs_user_check or triage is not None,
        adopted=adopted,
    )


def _recover_pushed_sha(
    conn: sqlite3.Connection, worktree: Path, task_id: str, pushed_sha: str
) -> str:
    """Record a previous push when the fetched branch confirms the local HEAD."""
    try:
        remote_sha = gitops.rev_parse(worktree, f"refs/remotes/origin/task/{task_id}")
    except gitops.GitError:
        return pushed_sha
    if remote_sha == pushed_sha:
        return pushed_sha
    head = gitops.rev_parse(worktree, "HEAD")
    if remote_sha != head:
        return pushed_sha
    try:
        base = gitops.merge_base(worktree, pushed_sha, head)
    except gitops.GitError:
        return pushed_sha
    if base != pushed_sha:
        return pushed_sha

    # Keep gated_sha at its previous value. Recovery only records the push.
    # The gate record reflects the commit from the last successful gate run.
    store.update_task(conn, task_id, pushed_sha=head)
    return head


def update_pull_request(
    conn: sqlite3.Connection,
    spec: TaskSpec,
    target: Target,
    *,
    token: str,
    log_path: Path,
    home: Path,
    rota_home: Path,
    timeout_sec: int | None = None,
) -> UpdateReport:
    """Check an open pull request and push a clean merge of the default branch."""
    task = store.get_task(conn, spec.id)
    if task is None:
        raise PullRequestFlowError(f"Task not found: {spec.id}")
    if task.state != TaskState.PR_OPEN:
        raise PullRequestFlowError(f"Task must be pr_open: {spec.id}")
    if not task.worktree or not task.test_sha or not task.pushed_sha or not task.pr_url:
        raise PullRequestFlowError(
            f"Task needs a worktree, test commit, pushed commit and PR URL: {spec.id}"
        )

    worktree = Path(task.worktree)
    main_ref = f"origin/{target.default_branch}"
    gitops.fetch(worktree)
    pushed_sha = _recover_pushed_sha(conn, worktree, spec.id, task.pushed_sha)
    merge = gitops.temporary_merge(worktree, main_ref)
    if not merge.ok:
        store.transition(
            conn, spec.id, TaskState.PR_OPEN, TaskState.CONFLICT, actor="rota"
        )
        return UpdateReport(state=TaskState.CONFLICT, conflicts=merge.conflicts)

    merged = gitops.rev_parse(worktree, "HEAD")
    try:
        detail = _run_setup(target, worktree, log_path)
        if detail is not None:
            raise PullRequestFlowError(f"Setup failed: {spec.id} ({detail})")
        changed = gitops.task_changed_paths(
            worktree, task.base_sha or task.test_sha, main_ref
        )
        plan = gate.plan_tests(target, task.grade, worktree, changed)
        report = gate.run_gates(
            spec,
            target,
            worktree,
            since=task.test_sha,
            main_ref=main_ref,
            log_path=log_path,
            plan=plan,
            timeout_sec=timeout_sec,
        )
    except BaseException:
        gitops.reset_to(worktree, pushed_sha)
        raise
    if not report.passed:
        gitops.reset_to(worktree, pushed_sha)
        github.comment_on_pull_request(
            url=task.pr_url,
            body=INTEGRATION_FAILED,
            token=token,
            home=home,
            rota_home=rota_home,
        )
        return UpdateReport(state=TaskState.PR_OPEN, gates=report)
    if merged == pushed_sha:
        gitops.reset_to(worktree, pushed_sha)
        return UpdateReport(state=TaskState.PR_OPEN, gates=report)

    gitops.reset_to(worktree, merged)
    try:
        for name in ("verify-light", "verify-deep", "needs-user"):
            github.remove_label(url=task.pr_url, name=name, token=token)
        gitops.update_task_branch(worktree, spec.id, pushed_sha)
    except BaseException:
        gitops.reset_to(worktree, pushed_sha)
        raise
    store.update_task(conn, spec.id, pushed_sha=merged, gated_sha=merged)
    github.comment_on_pull_request(
        url=task.pr_url,
        body=f"Updated to the latest {target.default_branch}.\n\nCommit: `{merged}`",
        token=token,
        home=home,
        rota_home=rota_home,
    )
    return UpdateReport(state=TaskState.PR_OPEN, gates=report, pushed_sha=merged)


def close_task(
    conn: sqlite3.Connection, task_id: str, target: Target, *, token: str
) -> None:
    """Clean up a task whose pull request was merged, and move it to closed."""
    task = store.get_task(conn, task_id)
    if task is None:
        raise PullRequestFlowError(f"Task not found: {task_id}")
    if task.state not in (TaskState.PR_OPEN, TaskState.CONFLICT) or not task.pr_url:
        raise PullRequestFlowError(f"Task needs an open pull request: {task_id}")

    status = github.pull_request_status(url=task.pr_url, token=token)
    if not status.merged:
        raise PullRequestFlowError(f"Pull request has not been merged: {task_id}")

    if task.worktree:
        worktree = Path(task.worktree)
        if worktree.exists():
            gitops.remove_worktree(target.path, worktree, force=True)
    gitops.prune_worktrees(target.path)
    branch = f"task/{task_id}"
    try:
        gitops.rev_parse(target.path, f"refs/heads/{branch}")
    except gitops.GitError:
        pass
    else:
        gitops.delete_branch(target.path, branch)
    store.transition(conn, task_id, task.state, TaskState.CLOSED, actor="rota")
