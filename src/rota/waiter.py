"""rota wait: wait for a pull request to be merged or closed."""

import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from rota import github, prflow, store
from rota.config import Target
from rota.models import Grade, Task, TaskState

CHECK_FAILURE_LIMIT = 10
TOKEN_REUSE_SEC = 45 * 60


class MergeWaitError(Exception):
    """The task cannot be waited on."""


class MergeCheckError(Exception):
    """Too many checks in a row failed."""


class Outcome(StrEnum):
    """How a wait ended."""

    MERGED = "merged"
    CLOSED = "closed"
    LIMIT = "limit"
    CHECKS_FAILED = "checks_failed"
    CHANGES_REQUESTED = "changes_requested"
    BEHIND = "behind"


@dataclass(frozen=True, slots=True, kw_only=True)
class MergeWaitReport:
    """How a wait ended. pr_state is None when no check has succeeded.

    task_id and state are None for a pull request without a task. review_label is
    the review label on the pull request at the last successful check,
    failed_checks the required checks that failed, and notified the events this
    run tried to notify, in order.
    """

    task_id: str | None
    state: TaskState | None
    pr_url: str
    pr_state: str | None
    merged: bool
    merged_at: str | None
    checks: int
    outcome: Outcome
    review_label: str | None
    failed_checks: tuple[str, ...]
    notified: tuple[str, ...]


def _now() -> datetime:
    return datetime.now(UTC)


def _check_stalled_review(
    review: github.ReviewState,
    label: str,
    *,
    url: str,
    token: str,
    notify: Callable[[str], None],
    now: Callable[[], datetime],
) -> None:
    """Retry one stalled review, then ask the user if the retry also stalls."""
    added = [event for event in review.events if event.name == label and event.added]
    if not added or now() - max(event.at for event in added) < timedelta(minutes=30):
        return
    last_fix = max(
        (
            index
            for index, event in enumerate(review.events)
            if event.name == "changes-requested" and not event.added
        ),
        default=-1,
    )
    count = sum(
        event.name == label and event.added for event in review.events[last_fix + 1 :]
    )
    if count == 1:
        github.remove_label(url=url, name=label, token=token)
        github.add_label(url=url, name=label, token=token)
    elif count >= 2:
        notify("review_stalled")


def _check_review(
    task: Task | None,
    review: github.ReviewState,
    label: str | None,
    *,
    pr_url: str,
    target: Target,
    token: str,
    notify: Callable[[str], None],
    now: Callable[[], datetime],
    merge_mode: str,
) -> tuple[Outcome | None, tuple[str, ...]]:
    """Apply the ordered merge-policy decisions for one successful PR query."""
    if review.state == "MERGED":
        return Outcome.MERGED, ()
    if review.state == "CLOSED":
        return Outcome.CLOSED, ()
    rules = github.check_rules(
        github=target.github, branch=target.default_branch, token=token
    )
    if not rules.names:
        raise MergeWaitError("The branch has no required checks")
    if "changes-requested" in review.labels:
        count = sum(
            event.name == "changes-requested" and event.added for event in review.events
        )
        if count == 1:
            return Outcome.CHANGES_REQUESTED, ()
        if count >= 2:
            notify("changes_requested_again")
        return None, ()
    comparison = None
    if rules.strict:
        comparison = github.compare(
            github=target.github,
            base=target.default_branch,
            head=review.head_sha,
            token=token,
        )
        if comparison.behind_by >= 1:
            return Outcome.BEHIND, ()
    if "needs-user" in review.labels:
        notify("user_wait")
        return None, ()
    if "review-overridden" in review.labels:
        return None, ()
    failed = tuple(
        name
        for name in rules.names
        if review.checks.get(name) == github.CheckResult.FAILED
    )
    if failed:
        return Outcome.CHECKS_FAILED, failed
    if any(
        review.checks.get(name) == github.CheckResult.UNACQUIRED for name in rules.names
    ):
        notify("ci_no_runner")
        return None, ()
    if any(
        review.checks.get(name) != github.CheckResult.PASSED for name in rules.names
    ):
        return None, ()
    if merge_mode == "user" or (task is None and review.author_type == "User"):
        notify("user_merge")
        return None, ()
    if label is None:
        light = False
        if task is not None:
            if comparison is None:
                comparison = github.compare(
                    github=target.github,
                    base=target.default_branch,
                    head=review.head_sha,
                    token=token,
                )
            light = (
                task.grade in (Grade.L1, Grade.L2)
                and not comparison.truncated
                and not prflow.user_check(
                    comparison.files, target.safety_paths, overridden=False
                )
            )
        github.add_label(
            url=pr_url,
            name="verify-light" if light else "verify-deep",
            token=token,
        )
    elif "user-approved" not in review.labels:
        _check_stalled_review(
            review, label, url=pr_url, token=token, notify=notify, now=now
        )
    return None, ()


def wait_for_merge(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    target: Target,
    token: Callable[[], str],
    notify: Callable[[str], None],
    interval_sec: int = 60,
    max_wait_min: int = 720,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = _now,
    merge_mode: str = "cloud",
) -> MergeWaitReport:
    """Check a pull request until it is merged, closed, needs the main, or times out."""
    return _wait(
        conn,
        task_id=task_id,
        pr_url=None,
        target=target,
        token=token,
        notify=notify,
        interval_sec=interval_sec,
        max_wait_min=max_wait_min,
        sleep=sleep,
        clock=clock,
        now=now,
        merge_mode=merge_mode,
    )


def _wait(
    conn: sqlite3.Connection,
    *,
    task_id: str | None,
    pr_url: str | None,
    target: Target,
    token: Callable[[], str],
    notify: Callable[[str], None],
    interval_sec: int,
    max_wait_min: int,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    now: Callable[[], datetime],
    merge_mode: str,
) -> MergeWaitReport:
    """Run the common checks, refreshing task state only for a task wait."""
    deadline = clock() + max_wait_min * 60
    checks = 0
    failures = 0
    check_token: str | None = None
    token_started_at = 0.0
    review: github.ReviewState | None = None
    review_label: str | None = None
    notified: list[str] = []
    failed_checks: tuple[str, ...] = ()
    outcome = Outcome.LIMIT
    task: Task | None = None

    def notify_once(event: str) -> None:
        if event not in notified:
            notified.append(event)
            try:
                notify(event)
            except Exception:
                pass

    while True:
        if task_id is not None:
            task = store.get_task(conn, task_id)
            if task is None or task.state not in (
                TaskState.PR_OPEN,
                TaskState.CONFLICT,
            ):
                raise MergeWaitError(f"Task must be pr_open or conflict: {task_id}")
            if not task.pr_url:
                raise MergeWaitError(f"Task needs a pull request URL: {task_id}")
            pr_url = task.pr_url
        assert pr_url is not None
        checks += 1
        try:
            if check_token is None or clock() - token_started_at >= TOKEN_REUSE_SEC:
                token_started_at = clock()
                try:
                    check_token = token()
                except RuntimeError:
                    raise github.GitHubError("Token issuance failed") from None
            review = github.review_state(url=pr_url, token=check_token)
            review_label = next(
                (label for label in github.REVIEW_LABELS if label in review.labels),
                None,
            )
            decision, failed_checks = _check_review(
                task,
                review,
                review_label,
                pr_url=pr_url,
                target=target,
                token=check_token,
                notify=notify_once,
                now=now,
                merge_mode=merge_mode,
            )
        except github.GitHubError:
            check_token = None
            failures += 1
            if failures >= CHECK_FAILURE_LIMIT:
                raise MergeCheckError("Ten consecutive merge checks failed") from None
        else:
            failures = 0
            if decision is not None:
                outcome = decision
                break
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(interval_sec, remaining))

    return MergeWaitReport(
        task_id=task_id,
        state=task.state if task else None,
        pr_url=pr_url,
        pr_state=review.state if review else None,
        merged=review.merged if review else False,
        merged_at=review.merged_at if review else None,
        checks=checks,
        outcome=outcome,
        review_label=review_label,
        failed_checks=failed_checks if outcome == Outcome.CHECKS_FAILED else (),
        notified=tuple(notified),
    )


def pull_request_url(value: str, *, github: str) -> str:
    """Return the canonical URL of a pull request in the target repository.

    value is a positive number without leading zeros, or
    https://github.com/<owner>/<repo>/pull/<number> whose <owner>/<repo> equals
    github ignoring case. The result is https://github.com/<github>/pull/<number>.
    Anything else raises MergeWaitError.
    """
    if re.fullmatch(r"[1-9][0-9]*", value):
        number = value
    else:
        match = re.fullmatch(
            r"https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]*)", value
        )
        if match is None or match[1].casefold() != github.casefold():
            raise MergeWaitError(
                "Pull request must be a number or a target repository URL"
            )
        number = match[2]
    return f"https://github.com/{github}/pull/{number}"


def wait_for_pull_request(
    conn: sqlite3.Connection,
    pr: str,
    *,
    target: Target,
    token: Callable[[], str],
    notify: Callable[[str], None],
    interval_sec: int = 60,
    max_wait_min: int = 720,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = _now,
    merge_mode: str = "cloud",
) -> MergeWaitReport:
    """Wait for a pull request without a task, as wait_for_merge does."""
    pr_url = pull_request_url(pr, github=target.github)
    if any(
        task.pr_url is not None and task.pr_url.casefold() == pr_url.casefold()
        for task in store.list_tasks(conn)
    ):
        raise MergeWaitError("Pull request belongs to a task; wait using its task id")
    return _wait(
        conn,
        task_id=None,
        pr_url=pr_url,
        target=target,
        token=token,
        notify=notify,
        interval_sec=interval_sec,
        max_wait_min=max_wait_min,
        sleep=sleep,
        clock=clock,
        now=now,
        merge_mode=merge_mode,
    )
