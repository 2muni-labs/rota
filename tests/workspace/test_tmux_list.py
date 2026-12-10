"""The fixed list-panes -a of the workspace tmux socket (m-ws-terminals, ADR 0058).

The answers below are those measured on tmux 3.8 on 2026-12-10 (task spec,
Confirmed facts). No test runs the real tmux.
"""

import dataclasses

import pytest

from rota.workspace import tmux
from rota.workspace.tmux import (
    CommandRefused,
    Completed,
    PaneEntry,
    TmuxError,
    check_argv,
    parse_pane_list,
)
from test_tmux import SOCKET, TMUX, FakeRunner, make

LIST = ("list-panes", "-a", "-F", tmux.LIST_FORMAT)
LIVE = b"85455\trota-x\t@0\tmain\t%0\t85456\t0\n"
DEAD = "85455\trota-x\t@1\t한글\t%1\t\t1\n".encode()
OTHER = b"85455\tother\t@2\ttmux\t%2\t85468\t0\n"


def listing(answer: Completed) -> FakeRunner:
    return FakeRunner(answers={LIST: answer})


def test_the_list_format_is_the_measured_one() -> None:
    assert tmux.LIST_FORMAT == (
        "#{pid}\t#{session_name}\t#{window_id}\t#{window_name}"
        "\t#{pane_id}\t#{pane_pid}\t#{pane_dead}"
    )
    assert {"LIST_FORMAT", "PaneEntry", "parse_pane_list"} <= set(tmux.__all__)


def test_check_argv_takes_the_fixed_list_panes() -> None:
    check_argv([TMUX, "-S", SOCKET, *LIST], tmux=TMUX, socket=SOCKET)


@pytest.mark.parametrize(
    "tail",
    [
        ("list-panes",),
        ("list-panes", "-a"),
        ("list-panes", "-a", "-F"),
        ("list-panes", "-a", "-F", "#{pane_id}"),
        ("list-panes", "-a", "-F", tmux.LIST_FORMAT + "\t#{pane_current_path}"),
        ("list-panes", "-s", "-F", tmux.LIST_FORMAT),
        ("list-panes", "-a", "-t", "=rota-x", "-F", tmux.LIST_FORMAT),
        ("list-panes", "-F", tmux.LIST_FORMAT, "-a"),
        ("list-panes", "-a", "-F", tmux.LIST_FORMAT, "-f", "1"),
        ("list-windows", "-a", "-F", tmux.LIST_FORMAT),
        ("list-sessions", "-F", tmux.LIST_FORMAT),
    ],
)
def test_check_argv_refuses_any_other_listing(tail: tuple[str, ...]) -> None:
    with pytest.raises(CommandRefused):
        check_argv([TMUX, "-S", SOCKET, *tail], tmux=TMUX, socket=SOCKET)


# --- parse_pane_list -------------------------------------------------------------


def test_parse_reads_the_measured_lines() -> None:
    assert parse_pane_list(OTHER + LIVE + DEAD) == [
        PaneEntry(85455, "other", "@2", "tmux", "%2", 85468, False),
        PaneEntry(85455, "rota-x", "@0", "main", "%0", 85456, False),
        PaneEntry(85455, "rota-x", "@1", "한글", "%1", None, True),
    ]


def test_parse_of_nothing_is_an_empty_list() -> None:
    assert parse_pane_list(b"") == []


def test_parse_takes_the_last_line_without_a_newline() -> None:
    assert parse_pane_list(LIVE.rstrip(b"\n")) == parse_pane_list(LIVE)


def test_parse_keeps_an_empty_window_name() -> None:
    [entry] = parse_pane_list(b"7\trota-x\t@0\t\t%0\t8\t0\n")
    assert entry.window_name == ""


def test_a_dead_pane_may_still_report_its_pid() -> None:
    [entry] = parse_pane_list(b"7\trota-x\t@0\tmain\t%0\t8\t1\n")
    assert entry.pane_pid == 8
    assert entry.dead is True


def test_entries_are_frozen() -> None:
    [entry] = parse_pane_list(LIVE)
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.session = "rota-y"  # type: ignore[misc]


def test_the_instance_key_matches_the_identity_key() -> None:
    [live, dead] = parse_pane_list(LIVE + DEAD)
    assert live.instance_key == (85455, "@0", "%0", 85456)
    identity = tmux.PaneIdentity(85455, "@0", "%0", 85456, 80, 24, False)
    assert live.instance_key == identity.instance_key
    assert dead.instance_key == (85455, "@1", "%1", None)


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xfe\n",
        LIVE + b"\n" + LIVE,
        b"\n",
        b"85455\trota-x\t@0\tmain\t%0\t85456\n",
        b"85455\trota-x\t@0\tmain\t%0\t85456\t0\textra\n",
        b"85455\trota-x\t@0\ta\tb\t%0\t85456\t0\n",
        b"0\trota-x\t@0\tmain\t%0\t85456\t0\n",
        b"-1\trota-x\t@0\tmain\t%0\t85456\t0\n",
        b"x\trota-x\t@0\tmain\t%0\t85456\t0\n",
        b"85455\t\t@0\tmain\t%0\t85456\t0\n",
        b"85455\trota-x\t0\tmain\t%0\t85456\t0\n",
        b"85455\trota-x\t@x\tmain\t%0\t85456\t0\n",
        b"85455\trota-x\t@0\tmain\t0\t85456\t0\n",
        b"85455\trota-x\t@0\tmain\t%01\t85456\t0\n",
        b"85455\trota-x\t@0\tmain\t%0\t\t0\n",
        b"85455\trota-x\t@0\tmain\t%0\t0\t0\n",
        b"85455\trota-x\t@0\tmain\t%0\t85456\t2\n",
        b"85455\trota-x\t@0\tmain\t%0\t85456\t\n",
        b"85455\trota-x\t@0\tmain\t%0\tx\t1\n",
    ],
)
def test_parse_refuses_a_malformed_listing(data: bytes) -> None:
    with pytest.raises(TmuxError):
        parse_pane_list(data)


def test_one_bad_line_drops_the_whole_listing() -> None:
    with pytest.raises(TmuxError):
        parse_pane_list(LIVE + b"bad\n" + OTHER)


def test_a_parse_error_does_not_carry_the_line() -> None:
    with pytest.raises(TmuxError) as caught:
        parse_pane_list(b"SECRET\trota-x\t@0\tmain\t%0\t1\t0\n")
    assert "SECRET" not in str(caught.value)


# --- Tmux.list_panes -------------------------------------------------------------


def test_list_panes_runs_the_fixed_command_and_parses() -> None:
    t, fake = make(listing(Completed(0, LIVE + DEAD, b"")))
    assert t.list_panes() == parse_pane_list(LIVE + DEAD)
    assert fake.calls == [LIST]
    assert fake.timeouts == [tmux.COMMAND_TIMEOUT]


@pytest.mark.parametrize(
    "stderr",
    [
        f"no server running on {SOCKET}\n".encode(),
        f"error connecting to {SOCKET} (No such file or directory)\n".encode(),
    ],
)
def test_list_panes_without_a_tmux_server_is_empty(stderr: bytes) -> None:
    t, _ = make(listing(Completed(1, b"", stderr)))
    assert t.list_panes() == []


@pytest.mark.parametrize(
    "answer",
    [
        Completed(
            1, b"", f"error connecting to {SOCKET} (Permission denied)\n".encode()
        ),
        Completed(1, b"", b"SECRET-ERR server exited unexpectedly\n"),
        Completed(1, b"SECRET-OUT", b""),
        Completed(2, b"", b"SECRET-ERR"),
        Completed(1, b"", b"SECRET no server running on x\n"),
    ],
)
def test_list_panes_fails_on_any_other_exit(answer: Completed) -> None:
    t, _ = make(listing(answer))
    with pytest.raises(TmuxError) as caught:
        t.list_panes()
    assert "SECRET" not in str(caught.value)


def test_list_panes_fails_on_a_malformed_answer() -> None:
    t, _ = make(listing(Completed(0, b"SECRET\n", b"")))
    with pytest.raises(TmuxError) as caught:
        t.list_panes()
    assert "SECRET" not in str(caught.value)
