"""rota wait reuses its installation token while it is young and works."""
# ruff: noqa: F811 - fixtures imported from test_waiter are used as parameters

import sqlite3

import pytest

from rota import waiter
from rota.github import GitHubError
from rota.waiter import Outcome
from test_waiter import (  # noqa: F401 - fixtures used by name
    MERGED,
    OPEN_PENDING,
    Hub,
    Time,
    Tokens,
    Wait,
    conn,
    hub,
    insert,
    pr,
    time_,
    tokens,
    wait,
)


def review_tokens(hub: Hub) -> list[object]:
    return [call[2] for call in hub.calls if call[0] == "review"]


def test_the_limit_stays_below_the_hour_a_token_lives() -> None:
    assert waiter.TOKEN_REUSE_SEC == 45 * 60


def test_checks_share_a_token(
    conn: sqlite3.Connection, hub: Hub, tokens: Tokens, wait: Wait
) -> None:
    insert(conn)
    hub.states = [OPEN_PENDING] * 5 + [MERGED]
    assert wait().outcome is Outcome.MERGED
    assert tokens.issued == ["token-1"]
    assert {call[-1] for call in hub.calls} == {"token-1"}


def test_a_token_is_replaced_once_it_reaches_the_limit(
    conn: sqlite3.Connection, hub: Hub, tokens: Tokens, wait: Wait
) -> None:
    insert(conn)
    hub.states = [OPEN_PENDING] * 6 + [MERGED]
    # Checks at 0, 15, 30, 45, 60, 75 and 90 minutes.
    wait(interval_sec=15 * 60)
    assert review_tokens(hub) == ["token-1"] * 3 + ["token-2"] * 3 + ["token-3"]


def test_a_token_is_kept_just_below_the_limit(
    conn: sqlite3.Connection, hub: Hub, tokens: Tokens, wait: Wait
) -> None:
    insert(conn)
    hub.states = [OPEN_PENDING, MERGED]
    wait(interval_sec=waiter.TOKEN_REUSE_SEC - 1)
    assert tokens.issued == ["token-1"]


def test_the_age_counts_from_before_the_token_was_issued(
    conn: sqlite3.Connection, hub: Hub, tokens: Tokens, time_: Time, wait: Wait
) -> None:
    def slow() -> str:
        token = tokens()
        time_.now += 50
        return token

    insert(conn)
    hub.states = [OPEN_PENDING, MERGED]
    wait(token=slow, interval_sec=waiter.TOKEN_REUSE_SEC - 50)
    assert tokens.issued == ["token-1", "token-2"]


@pytest.mark.parametrize("where", ["review", "compare"])
def test_a_failed_check_discards_the_token(
    conn: sqlite3.Connection,
    hub: Hub,
    tokens: Tokens,
    time_: Time,
    wait: Wait,
    where: str,
) -> None:
    """An expired token fails the check, also when the clock stood still in sleep."""
    insert(conn)
    if where == "review":
        hub.states = [OPEN_PENDING, GitHubError("401"), OPEN_PENDING, MERGED]
    else:
        hub.states = [OPEN_PENDING, pr(checks={}), OPEN_PENDING, MERGED]

        def break_second() -> None:
            second = len(time_.sleeps) == 1
            hub.compare_error = GitHubError("401") if second else None

        time_.on_sleep = break_second
    assert wait().outcome is Outcome.MERGED
    assert review_tokens(hub) == ["token-1", "token-1", "token-2", "token-2"]


def test_a_token_that_could_not_be_issued_is_asked_for_again(
    conn: sqlite3.Connection, hub: Hub, tokens: Tokens, wait: Wait
) -> None:
    insert(conn)
    tokens.fail_on = {1, 2}
    hub.states = [OPEN_PENDING, MERGED]
    report = wait()
    assert report.checks == 4
    assert tokens.issued == ["token-1", "token-2", "token-3"]
    assert review_tokens(hub) == ["token-3", "token-3"]
