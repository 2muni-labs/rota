"""tmux on the workspace's own socket, limited to a fixed command list (m-ws-tmux).

No test runs the real tmux: a fake runner answers, and it checks every argv it
receives against check_argv again. The tmux answers below are those measured on
tmux 3.8 on 2026-12-10 (task spec, Confirmed facts).
"""

import dataclasses
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from rota.workspace import tmux
from rota.workspace.tmux import (
    CommandRefused,
    Completed,
    PaneIdentity,
    Tmux,
    TmuxError,
    TmuxSetupError,
    check_argv,
)

TMUX = "/opt/local/bin/tmux"
SOCKET = "/Users/u/.rota/workspace/tmux.sock"
FMT = tmux.IDENTITY_FORMAT
OK = Completed(0, b"", b"")


def tail_of(argv: Sequence[str]) -> tuple[str, ...]:
    assert list(argv[:3]) == [TMUX, "-S", SOCKET]
    return tuple(argv[3:])


@dataclass
class FakeRunner:
    """Answers by the command's tail; records every call after checking it."""

    answers: dict[tuple[str, ...], Completed] = field(default_factory=dict)
    calls: list[tuple[str, ...]] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)

    def __call__(self, argv: Sequence[str], timeout: float) -> Completed:
        assert isinstance(argv, Sequence) and not isinstance(argv, str)
        check_argv(argv, tmux=TMUX, socket=SOCKET)
        tail = tail_of(argv)
        self.calls.append(tail)
        self.timeouts.append(timeout)
        return self.answers.get(tail, OK)


def make(runner: FakeRunner | None = None) -> tuple[Tmux, FakeRunner]:
    fake = FakeRunner() if runner is None else runner
    return Tmux(Path(TMUX), Path(SOCKET), fake), fake


def good_setup_answers() -> dict[tuple[str, ...], Completed]:
    return {
        ("list-keys",): Completed(0, b"", b""),
        ("show-options", "-gv", "default-command"): Completed(
            0, b"/usr/bin/false\n", b""
        ),
        ("show-options", "-gv", "remain-on-exit"): Completed(0, b"on\n", b""),
        ("show-options", "-gv", "mouse"): Completed(0, b"off\n", b""),
    }


SETUP_CALLS = [
    ("unbind-key", "-a"),
    ("unbind-key", "-a", "-T", "copy-mode"),
    ("unbind-key", "-a", "-T", "copy-mode-vi"),
    ("unbind-key", "-a", "-T", "move"),
    ("unbind-key", "-a", "-T", "root"),
    ("set-option", "-g", "default-command", "/usr/bin/false"),
    ("set-option", "-g", "remain-on-exit", "on"),
    ("set-option", "-g", "mouse", "off"),
]
VERIFY_CALLS = [
    ("list-keys",),
    ("show-options", "-gv", "default-command"),
    ("show-options", "-gv", "remain-on-exit"),
    ("show-options", "-gv", "mouse"),
]


# --- constants ---------------------------------------------------------------


def test_constants() -> None:
    assert tmux.SETUP_KEY_TABLES == ("copy-mode", "copy-mode-vi", "move", "root")
    assert tmux.GLOBAL_OPTIONS == (
        ("default-command", "/usr/bin/false"),
        ("remain-on-exit", "on"),
        ("mouse", "off"),
    )
    assert FMT == (
        "#{pid}\t#{window_id}\t#{pane_id}\t#{pane_pid}"
        "\t#{pane_width}\t#{pane_height}\t#{pane_dead}"
    )
    assert tmux.MAX_SIZE == 1000
    assert tmux.COMMAND_TIMEOUT == 5.0
    assert issubclass(TmuxSetupError, TmuxError)
    assert not issubclass(CommandRefused, TmuxError)


def test_completed_and_identity_are_frozen() -> None:
    done = Completed(0, b"", b"")
    pane = PaneIdentity(10, "@1", "%2", 30, 80, 24, False)
    with pytest.raises(dataclasses.FrozenInstanceError):
        done.returncode = 1  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        pane.pane_pid = 31  # type: ignore[misc]


def test_instance_key() -> None:
    pane = PaneIdentity(10, "@1", "%2", 30, 80, 24, False)
    assert pane.instance_key == (10, "@1", "%2", 30)


# --- check_argv ----------------------------------------------------------------


ALLOWED_TAILS = [
    *SETUP_CALLS,
    *VERIFY_CALLS,
    ("display-message", "-p", "-t", "%0", FMT),
    ("display-message", "-p", "-t", "%123456789", FMT),
    ("set-option", "-w", "-t", "@0", "window-size", "manual"),
    ("set-option", "-w", "-t", "@17", "window-size", "manual"),
    ("resize-window", "-t", "@3", "-x", "1", "-y", "1000"),
    ("resize-window", "-t", "@3", "-x", "1000", "-y", "1"),
    ("resize-window", "-t", "@3", "-x", "100", "-y", "30"),
    # One grouped session per instance (m-ws-group, ADR 0059).
    ("new-session", "-d", "-t", "%0", "-s", "ws-p0"),
    ("new-session", "-d", "-t", "%42", "-s", "ws-p42"),
    ("new-session", "-d", "-t", "%123456789", "-s", "ws-p123456789"),
    ("select-window", "-t", "=ws-p0:@0"),
    ("select-window", "-t", "=ws-p42:@17"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=ws-p0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=ws-p42"),
    ("kill-session", "-t", "=ws-p0"),
    ("kill-session", "-t", "=ws-p42"),
]


@pytest.mark.parametrize("tail", ALLOWED_TAILS)
def test_check_argv_takes_the_fixed_list(tail: tuple[str, ...]) -> None:
    check_argv([TMUX, "-S", SOCKET, *tail], tmux=TMUX, socket=SOCKET)
    check_argv((TMUX, "-S", SOCKET, *tail), tmux=TMUX, socket=SOCKET)


REFUSED_TAILS = [
    (),
    ("capture-pane", "-e", "-p", "-t", "%0"),
    ("refresh-client",),
    ("send-keys", "-t", "%0", "ls", "Enter"),
    ("new-window",),
    ("new-window", "/bin/sh"),
    ("new-session", "-d"),
    ("respawn-pane", "-k", "-t", "%0"),
    ("run-shell", "true"),
    ("source-file", "/tmp/x.conf"),
    ("kill-server",),
    ("kill-session", "-t", "$0"),
    ("list-windows",),
    ("list-panes", "-a"),
    ("detach-client", "-a"),
    ("pipe-pane", "-t", "%0", "/bin/sh"),
    ("if-shell", "true", "new-window"),
    ("display-popup", "/bin/sh"),
    ("bind-key", "c", "new-window"),
    ("set-hook", "-g", "client-attached", "run-shell /bin/sh"),
    ("kill-pane", "-t", "%0"),
    ("select-window", "-t", "@0"),
    ("command-prompt",),
    ("split-window",),
    ("split-window", "-t", "%0", "/bin/sh"),
    ("set-environment", "-g", "PATH", "/tmp"),
    ("load-buffer", "/etc/passwd"),
    # unbind-key other than the setup forms
    ("unbind-key", "-a", "-T", "prefix"),
    ("unbind-key", "-a", "-T", "copy-mode", "extra"),
    ("unbind-key", "c"),
    ("unbind-key",),
    # set-option other than the three pairs
    ("set-option", "-g", "default-command", "/bin/sh"),
    ("set-option", "-g", "default-command", ""),
    ("set-option", "-g", "remain-on-exit", "off"),
    ("set-option", "-g", "mouse", "on"),
    ("set-option", "-g", "status", "off"),
    ("set-option", "-g", "default-shell", "/bin/sh"),
    ("set-option", "default-command", "/usr/bin/false"),
    ("set-option", "-gq", "mouse", "off"),
    ("set-option", "-g", "mouse", "off", ";", "new-window"),
    # show-options other than the three names
    ("show-options", "-gv", "status"),
    ("show-options", "-gv"),
    ("show-options", "-g", "mouse"),
    ("list-keys", "-T", "root"),
    # display-message other than the identity form
    ("display-message", "-p", "-t", "%0", "#{pane_id}"),
    ("display-message", "-p", "-t", "%0", FMT + "#{pane_title}"),
    ("display-message", "-t", "%0", FMT),
    ("display-message", "-p", "%0", FMT),
    ("display-message", "-p", "-t", "@0", FMT),
    ("display-message", "-p", "-t", "probe:%0", FMT),
    ("display-message", "-p", "-t", "%0", FMT, ";", "new-window"),
    ("display-message", "-p", "-t", ";", FMT),
    # window-size other than manual
    ("set-option", "-w", "-t", "@0", "window-size", "latest"),
    ("set-option", "-w", "-t", "%0", "window-size", "manual"),
    ("set-option", "-w", "-t", "$0", "window-size", "manual"),
    ("set-option", "-wg", "window-size", "manual"),
    # resize-window with a bad target or number
    ("resize-window", "-t", "@3", "-x", "0", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "1001", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "100", "-y", "0"),
    ("resize-window", "-t", "@3", "-x", "100", "-y", "1001"),
    ("resize-window", "-t", "@3", "-x", "080", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "+80", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", " 80", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "80 ", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "-80", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "８０", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "80.0", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "8_0", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "80\n", "-y", "30"),
    ("resize-window", "-t", "@3", "-x", "80", "-y", "30;"),
    ("resize-window", "-t", "@3", "-x", "80", "-y", "30", ";", "new-window"),
    ("resize-window", "-t", "@3", "-y", "30", "-x", "80"),
    ("resize-window", "-t", "@3", "-x", "80"),
    ("resize-window", "-t", "%3", "-x", "80", "-y", "30"),
    ("resize-window", "-A", "-t", "@3"),
    # attach-session other than the one form; never a window id any more
    ("attach-session", "-E", "-f", "ignore-size", "-t", "@0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "@42"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "ws-p0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=rota-x"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=ws-p0:@0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=ws-p01"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=ws-p"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=ws-p1234567890"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=WS-p0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "==ws-p0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=ws-p0 "),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "=ws-p0\n"),
    ("attach-session", "-t", "@0"),
    ("attach-session", "-E", "-t", "@0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "$0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "%0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "probe"),
    ("attach-session", "-E", "-f", "ignore-size,read-only", "-t", "@0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "@0", ";", "new-window"),
    ("attach-session", "-d", "-E", "-f", "ignore-size", "-t", "@0"),
    ("attach-session", "-t", "@0", "-E", "-f", "ignore-size"),
    ("attach-session", "-E", "-f", "ignore-size", "-c", "/tmp", "-t", "@0"),
    ("attach-session", "-E", "-f", "ignore-size", "-t", "@0", "-r"),
    # new-session other than the one form
    ("new-session", "-d", "-t", "%0", "-s", "ws-p1"),
    ("new-session", "-d", "-t", "%0", "-s", "=ws-p0"),
    ("new-session", "-d", "-t", "@0", "-s", "ws-p0"),
    ("new-session", "-d", "-t", "rota-x", "-s", "ws-p0"),
    ("new-session", "-d", "-t", "=%0", "-s", "ws-p0"),
    ("new-session", "-d", "-t", "%0", "-s", "rota-y"),
    ("new-session", "-d", "-t", "%01", "-s", "ws-p01"),
    ("new-session", "-t", "%0", "-s", "ws-p0"),
    ("new-session", "-d", "-s", "ws-p0"),
    ("new-session", "-d", "-s", "ws-p0", "-t", "%0"),
    ("new-session", "-d", "-t", "%0", "-s", "ws-p0", "/bin/sh"),
    ("new-session", "-d", "-t", "%0", "-s", "ws-p0", "-c", "/tmp"),
    ("new-session", "-d", "-t", "%0", "-s", "ws-p0", ";", "new-window"),
    ("new-session", "-A", "-d", "-t", "%0", "-s", "ws-p0"),
    # select-window other than the one form
    ("select-window", "-t", "ws-p0:@0"),
    ("select-window", "-t", "=rota-x:@0"),
    ("select-window", "-t", "=ws-p0"),
    ("select-window", "-t", "=ws-p0:"),
    ("select-window", "-t", "=ws-p0:@0.0"),
    ("select-window", "-t", "=ws-p0:%0"),
    ("select-window", "-t", "=ws-p0:@01"),
    ("select-window", "-t", "=ws-p0:@0:@1"),
    ("select-window", "-t", "@0"),
    ("select-window", "-l", "-t", "=ws-p0:@0"),
    ("select-window", "-t", "=ws-p0:@0", ";", "new-window"),
    # kill-session other than the one form
    ("kill-session", "-t", "ws-p0"),
    ("kill-session", "-t", "=rota-x"),
    ("kill-session", "-t", "rota-x"),
    ("kill-session", "-t", "=ws-p0:@0"),
    ("kill-session", "-t", "=ws-p01"),
    ("kill-session", "-a", "-t", "=ws-p0"),
    ("kill-session", "-C", "-t", "=ws-p0"),
    ("kill-session",),
    ("kill-session", "-t", "=ws-p0", ";", "kill-server"),
    ("kill-server",),
    ("-S", "/tmp/x", "list-keys"),
    ("-L", "default", "list-keys"),
    ("-f", "/tmp/x.conf", "list-keys"),
    ("list-keys", "-S", "/tmp/x"),
]


@pytest.mark.parametrize("tail", REFUSED_TAILS)
def test_check_argv_refuses_everything_else(tail: tuple[str, ...]) -> None:
    with pytest.raises(CommandRefused):
        check_argv([TMUX, "-S", SOCKET, *tail], tmux=TMUX, socket=SOCKET)


BAD_WINDOWS = [
    "probe:@1",
    "=@1",
    "@1.0",
    "{last}",
    "{marked}",
    "~",
    "@1:",
    "@",
    "@01",
    "@-1",
    "@1;",
    "@1 ",
    " @1",
    "@1\n",
    "@１",
    "@x",
    "@1234567890",
    "",
    ";",
    "1",
    "%1",
    "$1",
]
BAD_PANES = [
    "probe:%1",
    "=%1",
    "%1.0",
    "{last}",
    "{marked}",
    "~",
    "@1.%1",
    "%",
    "%01",
    "%-1",
    "%1;",
    "%1 ",
    " %1",
    "%1\n",
    "%１",
    "%x",
    "%1234567890",
    "",
    ";",
    "1",
    "@1",
    "$1",
]


@pytest.mark.parametrize("window", BAD_WINDOWS)
def test_check_argv_refuses_a_bad_window_id(window: str) -> None:
    for tail in (
        ("set-option", "-w", "-t", window, "window-size", "manual"),
        ("resize-window", "-t", window, "-x", "80", "-y", "24"),
        ("attach-session", "-E", "-f", "ignore-size", "-t", window),
        ("select-window", "-t", f"=ws-p1:{window}"),
    ):
        with pytest.raises(CommandRefused):
            check_argv([TMUX, "-S", SOCKET, *tail], tmux=TMUX, socket=SOCKET)


@pytest.mark.parametrize("pane", BAD_PANES)
def test_check_argv_refuses_a_bad_pane_id(pane: str) -> None:
    with pytest.raises(CommandRefused):
        check_argv(
            [TMUX, "-S", SOCKET, "display-message", "-p", "-t", pane, FMT],
            tmux=TMUX,
            socket=SOCKET,
        )


@pytest.mark.parametrize(
    "head",
    [
        ["/usr/bin/tmux", "-S", SOCKET],
        ["tmux", "-S", SOCKET],
        [TMUX, "-S", "/tmp/other.sock"],
        [TMUX, "-L", SOCKET],
        [TMUX, "-L", "default"],
        [TMUX, SOCKET],
        [TMUX, "-S", SOCKET, "-f", "/dev/null"],
        [TMUX, "-S"],
        [TMUX],
        [],
    ],
)
def test_check_argv_needs_the_tmux_path_and_the_socket(head: list[str]) -> None:
    with pytest.raises(CommandRefused):
        check_argv([*head, "list-keys"], tmux=TMUX, socket=SOCKET)


def test_check_argv_refuses_a_string() -> None:
    with pytest.raises(CommandRefused):
        check_argv(f"{TMUX} -S {SOCKET} list-keys", tmux=TMUX, socket=SOCKET)  # type: ignore[arg-type]


# --- Tmux ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tmux_path", "socket"),
    [("tmux", SOCKET), (TMUX, "tmux.sock"), ("bin/tmux", "a/b.sock")],
)
def test_tmux_needs_absolute_paths(tmux_path: str, socket: str) -> None:
    with pytest.raises(ValueError):
        Tmux(Path(tmux_path), Path(socket), FakeRunner())


def test_setup_sends_the_fixed_sequence_then_verifies() -> None:
    t, fake = make(FakeRunner(answers=good_setup_answers()))
    t.setup()
    assert fake.calls == SETUP_CALLS + VERIFY_CALLS
    assert fake.timeouts == [tmux.COMMAND_TIMEOUT] * len(fake.calls)


def test_setup_a_second_time_ignores_the_unbind_exit_codes() -> None:
    # tmux 3.8 answers 1 ("table … doesn't exist") for tables already cleared.
    answers = good_setup_answers()
    for tail in SETUP_CALLS[:4]:
        answers[tail] = Completed(1, b"", b"table x doesn't exist\n")
    t, fake = make(FakeRunner(answers=answers))
    t.setup()
    assert fake.calls == SETUP_CALLS + VERIFY_CALLS


@pytest.mark.parametrize("index", range(5, 8))
def test_setup_stops_when_a_set_option_fails(index: int) -> None:
    answers = good_setup_answers()
    answers[SETUP_CALLS[index]] = Completed(1, b"", b"invalid option\n")
    t, fake = make(FakeRunner(answers=answers))
    with pytest.raises(TmuxError):
        t.setup()
    assert fake.calls == SETUP_CALLS[: index + 1]


@pytest.mark.parametrize(
    ("tail", "answer"),
    [
        (("list-keys",), Completed(0, b"bind-key -T root C-b new-window\n", b"")),
        (("list-keys",), Completed(0, b"\n", b"")),
        (("list-keys",), Completed(1, b"", b"")),
        (("show-options", "-gv", "default-command"), Completed(0, b"\n", b"")),
        (("show-options", "-gv", "default-command"), Completed(0, b"/bin/zsh\n", b"")),
        (
            ("show-options", "-gv", "default-command"),
            Completed(0, b"/usr/bin/false", b""),
        ),
        (
            ("show-options", "-gv", "default-command"),
            Completed(0, b"/usr/bin/false\n\n", b""),
        ),
        (
            ("show-options", "-gv", "default-command"),
            Completed(1, b"/usr/bin/false\n", b""),
        ),
        (("show-options", "-gv", "remain-on-exit"), Completed(0, b"off\n", b"")),
        (("show-options", "-gv", "remain-on-exit"), Completed(0, b" on\n", b"")),
        (("show-options", "-gv", "mouse"), Completed(0, b"on\n", b"")),
        (("show-options", "-gv", "mouse"), Completed(1, b"", b"invalid option\n")),
    ],
)
def test_verify_refuses_a_socket_that_is_not_set_up(
    tail: tuple[str, ...], answer: Completed
) -> None:
    answers = good_setup_answers()
    answers[tail] = answer
    t, _ = make(FakeRunner(answers=answers))
    with pytest.raises(TmuxSetupError):
        t.verify()
    t2, _ = make(FakeRunner(answers=answers))
    with pytest.raises(TmuxSetupError):
        t2.setup()


def test_verify_alone_sends_only_the_checks() -> None:
    t, fake = make(FakeRunner(answers=good_setup_answers()))
    t.verify()
    assert fake.calls == VERIFY_CALLS


def test_errors_do_not_carry_what_tmux_printed() -> None:
    answers = good_setup_answers()
    answers[("list-keys",)] = Completed(0, b"bind-key SECRET-OUT\n", b"SECRET-ERR\n")
    t, _ = make(FakeRunner(answers=answers))
    with pytest.raises(TmuxSetupError) as caught:
        t.verify()
    assert "SECRET" not in str(caught.value)
    fake = FakeRunner()
    fake.answers[("resize-window", "-t", "@1", "-x", "80", "-y", "24")] = Completed(
        1, b"SECRET-OUT", b"SECRET-ERR can't find window"
    )
    t, _ = make(fake)
    with pytest.raises(TmuxError) as caught2:
        t.resize_window("@1", 80, 24)
    assert "SECRET" not in str(caught2.value)


SECRET = Completed(1, b"SECRET-OUT", b"SECRET-ERR")


@pytest.mark.parametrize(
    "case",
    [
        "identify_exit",
        "identify_line",
        "set_window_manual",
        "set_option",
        "show_options",
    ],
)
def test_no_error_carries_what_tmux_printed(case: str) -> None:
    answers = good_setup_answers()
    ident = ("display-message", "-p", "-t", "%5", FMT)
    if case == "identify_exit":
        answers[ident] = SECRET
    elif case == "identify_line":
        answers[ident] = Completed(0, b"SECRET\t@0\t%0\n", b"SECRET-ERR")
    elif case == "set_window_manual":
        answers[("set-option", "-w", "-t", "@1", "window-size", "manual")] = SECRET
    elif case == "set_option":
        answers[SETUP_CALLS[5]] = SECRET
    else:
        answers[VERIFY_CALLS[2]] = Completed(0, b"SECRET\n", b"SECRET-ERR")
    t, _ = make(FakeRunner(answers=answers))
    with pytest.raises(TmuxError) as caught:
        if case.startswith("identify"):
            t.identify("%5")
        elif case == "set_window_manual":
            t.set_window_manual("@1")
        else:
            t.setup()
    assert "SECRET" not in str(caught.value)


# --- identify ------------------------------------------------------------------


def identity_answer(pane: str, line: bytes) -> FakeRunner:
    return FakeRunner(
        answers={("display-message", "-p", "-t", pane, FMT): Completed(0, line, b"")}
    )


def test_identify_reads_the_measured_line() -> None:
    t, fake = make(identity_answer("%0", b"94859\t@0\t%0\t94860\t80\t24\t0\n"))
    assert t.identify("%0") == PaneIdentity(94859, "@0", "%0", 94860, 80, 24, False)
    assert fake.calls == [("display-message", "-p", "-t", "%0", FMT)]
    assert fake.timeouts == [tmux.COMMAND_TIMEOUT]


def test_identify_reads_a_dead_pane() -> None:
    t, _ = make(identity_answer("%12", b"7\t@4\t%12\t99\t100\t30\t1\n"))
    pane = t.identify("%12")
    assert pane.dead is True
    assert pane.instance_key == (7, "@4", "%12", 99)


@pytest.mark.parametrize(
    "line",
    [
        # a pane that does not exist: tmux 3.8 answered exit 0, an empty
        # #{pane_id} and the server's #{pid} (measured one variable at a time;
        # this full line is built from those answers)
        b"94859\t\t\t\t\t\t\n",
        b"\n",
        b"",
        # another pane answered (tmux resolved the target to %0)
        b"94859\t@0\t%0\t94860\t80\t24\t0\n",
        # malformed
        b"94859\t@0\t%5\t94860\t80\t24\n",
        b"94859\t@0\t%5\t94860\t80\t24\t0\tx\n",
        b"94859\t@0\t%5\t94860\t80\t24\t0\n94859\t@0\t%5\t94860\t80\t24\t0\n",
        b"94859\t@0\t%5\t94860\t80\t24\t0\n\n",
        b"94859\t@0\t%5\t94860\t80\t24\t2\n",
        b"94859\t@0\t%5\t94860\t80\t24\t\n",
        b"0\t@0\t%5\t94860\t80\t24\t0\n",
        b"94859\t@0\t%5\t0\t80\t24\t0\n",
        b"94859\t@0\t%5\t94860\t0\t24\t0\n",
        b"94859\t@0\t%5\t94860\t80\t0\t0\n",
        b"-1\t@0\t%5\t94860\t80\t24\t0\n",
        b"94859\t@0\t%5\t+5\t80\t24\t0\n",
        "94859\t@0\t%5\t０5\t80\t24\t0\n".encode(),
        b"94859\t@0\t%5\t094860\t80\t24\t0\n",
        b"94859\t0\t%5\t94860\t80\t24\t0\n",
        b"94859\t@x\t%5\t94860\t80\t24\t0\n",
        b"94859\t@01\t%5\t94860\t80\t24\t0\n",
        b"94859\t@-1\t%5\t94860\t80\t24\t0\n",
        b"9_4859\t@0\t%5\t94860\t80\t24\t0\n",
        b"94859\t@0\t%5\t94860\t8_0\t24\t0\n",
        b"94859\t@0\t%5\t94860\t80\t24\t0 \n",
        b"94859\t@0\t%5\t94860\t80 \t24\t0\n",
        b"94859 @0 %5 94860 80 24 0\n",
        b"\xff\xfe\t@0\t%5\t94860\t80\t24\t0\n",
    ],
)
def test_identify_refuses_anything_but_the_requested_pane(line: bytes) -> None:
    t, _ = make(identity_answer("%5", line))
    with pytest.raises(TmuxError):
        t.identify("%5")


def test_identify_takes_the_line_without_a_final_newline() -> None:
    t, _ = make(identity_answer("%5", b"1\t@2\t%5\t3\t4\t5\t0"))
    assert t.identify("%5") == PaneIdentity(1, "@2", "%5", 3, 4, 5, False)


def test_identify_fails_on_a_non_zero_exit() -> None:
    fake = FakeRunner(
        answers={
            ("display-message", "-p", "-t", "%5", FMT): Completed(
                1, b"1\t@2\t%5\t3\t4\t5\t0\n", b"no server running\n"
            )
        }
    )
    t, _ = make(fake)
    with pytest.raises(TmuxError):
        t.identify("%5")


@pytest.mark.parametrize("pane", BAD_PANES)
def test_identify_refuses_a_bad_pane_without_running_tmux(pane: str) -> None:
    t, fake = make()
    with pytest.raises(CommandRefused):
        t.identify(pane)
    assert fake.calls == []


# --- windows ---------------------------------------------------------------------


def test_set_window_manual() -> None:
    t, fake = make()
    t.set_window_manual("@3")
    assert fake.calls == [("set-option", "-w", "-t", "@3", "window-size", "manual")]


def test_resize_window() -> None:
    t, fake = make()
    t.resize_window("@3", 100, 30)
    t.resize_window("@3", 1, 1000)
    assert fake.calls == [
        ("resize-window", "-t", "@3", "-x", "100", "-y", "30"),
        ("resize-window", "-t", "@3", "-x", "1", "-y", "1000"),
    ]


@pytest.mark.parametrize("method", ["set_window_manual", "resize_window"])
def test_window_commands_fail_on_a_non_zero_exit(method: str) -> None:
    fake = FakeRunner()
    fake.answers[("set-option", "-w", "-t", "@9", "window-size", "manual")] = Completed(
        1, b"", b"can't find window: @9\n"
    )
    fake.answers[("resize-window", "-t", "@9", "-x", "80", "-y", "24")] = Completed(
        1, b"", b"can't find window: @9\n"
    )
    t, _ = make(fake)
    with pytest.raises(TmuxError):
        if method == "set_window_manual":
            t.set_window_manual("@9")
        else:
            t.resize_window("@9", 80, 24)


@pytest.mark.parametrize(
    ("cols", "rows"),
    [
        (0, 24),
        (80, 0),
        (1001, 24),
        (80, 1001),
        (-1, 24),
        (True, 24),
        (80, False),
        (80.0, 24),
        ("80", 24),
        (None, 24),
    ],
)
def test_resize_window_refuses_a_bad_size(cols: object, rows: object) -> None:
    t, fake = make()
    with pytest.raises(CommandRefused):
        t.resize_window("@3", cols, rows)  # type: ignore[arg-type]
    assert fake.calls == []


@pytest.mark.parametrize("window", BAD_WINDOWS)
def test_window_commands_refuse_a_bad_window(window: str) -> None:
    t, fake = make()
    with pytest.raises(CommandRefused):
        t.set_window_manual(window)
    with pytest.raises(CommandRefused):
        t.resize_window(window, 80, 24)
    with pytest.raises(CommandRefused):
        t.attach_argv(window)
    with pytest.raises(CommandRefused):
        t.select_group_window("ws-p1", window)
    with pytest.raises(CommandRefused):
        t.open_group("%1", window)
    assert fake.calls == []


def test_attach_argv_is_built_but_not_run() -> None:
    t, fake = make()
    assert t.attach_argv("ws-p7") == [
        TMUX,
        "-S",
        SOCKET,
        "attach-session",
        "-E",
        "-f",
        "ignore-size",
        "-t",
        "=ws-p7",
    ]
    assert fake.calls == []


def test_the_default_runner_is_run_subprocess() -> None:
    t = Tmux(Path(TMUX), Path(SOCKET))
    assert t.attach_argv("ws-p0")[0] == TMUX


# --- run_subprocess --------------------------------------------------------------


PROGRAM = """
import os, sys
data = sys.stdin.read()
env = os.environ
seen = (sys.argv[1:], data, env.get("TMUX"), env.get("TMUX_PANE"), env.get("KEEP"))
sys.stdout.write(repr(seen))
sys.stderr.write("err")
sys.exit(3)
"""


def test_run_subprocess_runs_the_argv_without_a_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    monkeypatch.setenv("TMUX_PANE", "%9")
    monkeypatch.setenv("KEEP", "yes")
    done = tmux.run_subprocess(
        [sys.executable, "-c", PROGRAM, "a b", "$HOME", ";", "*"], 10.0
    )
    assert done.returncode == 3
    assert done.stderr == b"err"
    assert done.stdout.decode() == repr(
        (["a b", "$HOME", ";", "*"], "", None, None, "yes")
    )
    assert os.environ["TMUX"] == "/tmp/tmux-1/default,1,0"


def test_run_subprocess_turns_a_timeout_into_tmux_error() -> None:
    with pytest.raises(TmuxError) as caught:
        tmux.run_subprocess([sys.executable, "-c", "import time; time.sleep(30)"], 0.3)
    assert caught.value.__suppress_context__


def test_run_subprocess_turns_a_missing_program_into_tmux_error(
    tmp_path: Path,
) -> None:
    with pytest.raises(TmuxError) as caught:
        tmux.run_subprocess([str(tmp_path / "no-tmux"), "list-keys"], 5.0)
    assert caught.value.__suppress_context__


# --- grouped sessions (m-ws-group, ADR 0059) -------------------------------------

BAD_GROUPS = [
    "",
    "ws-p",
    "ws-p01",
    "ws-p-1",
    "ws-p1234567890",
    "=ws-p1",
    "ws-p1:",
    "ws-p1 ",
    "ws-p1\n",
    "WS-p1",
    "rota-x",
    "ws-p１",
    "%1",
    "@1",
]


def test_group_name_follows_the_pane_number() -> None:
    assert tmux.group_name("%0") == "ws-p0"
    assert tmux.group_name("%42") == "ws-p42"
    assert tmux.group_name("%123456789") == "ws-p123456789"
    assert tmux.GROUP_NAME.fullmatch("ws-p42")
    assert not tmux.GROUP_NAME.fullmatch("ws-p042")
    assert "GROUP_NAME" in tmux.__all__
    assert "group_name" in tmux.__all__


@pytest.mark.parametrize("pane", BAD_PANES)
def test_group_name_refuses_a_bad_pane(pane: str) -> None:
    with pytest.raises(CommandRefused):
        tmux.group_name(pane)


def test_open_group_replaces_a_leftover_then_creates_and_selects() -> None:
    t, fake = make()
    assert t.open_group("%7", "@3") == "ws-p7"
    assert fake.calls == [
        ("kill-session", "-t", "=ws-p7"),
        ("new-session", "-d", "-t", "%7", "-s", "ws-p7"),
        ("select-window", "-t", "=ws-p7:@3"),
    ]
    assert fake.timeouts == [tmux.COMMAND_TIMEOUT] * 3


def test_open_group_ignores_a_missing_leftover() -> None:
    # Measured on tmux 3.8: exit 1 and "can't find session: ws-p7".
    missing = Completed(1, b"", b"can't find session: ws-p7\n")
    t, fake = make(FakeRunner({("kill-session", "-t", "=ws-p7"): missing}))
    assert t.open_group("%7", "@3") == "ws-p7"
    assert len(fake.calls) == 3


@pytest.mark.parametrize(
    "failing",
    [
        ("new-session", "-d", "-t", "%7", "-s", "ws-p7"),
        ("select-window", "-t", "=ws-p7:@3"),
    ],
)
def test_open_group_cleans_up_and_fails_when_a_step_fails(
    failing: tuple[str, ...],
) -> None:
    bad = Completed(1, b"", b"secret tmux text\n")
    t, fake = make(FakeRunner({failing: bad}))
    with pytest.raises(TmuxError) as raised:
        t.open_group("%7", "@3")
    assert "secret" not in str(raised.value)
    assert fake.calls[-1] == ("kill-session", "-t", "=ws-p7")
    assert fake.calls.index(failing) == len(fake.calls) - 2
    assert fake.calls.count(("select-window", "-t", "=ws-p7:@3")) <= 1


@dataclass
class RaisingRunner(FakeRunner):
    """Raises a TmuxError, as run_subprocess does on a timeout.

    ``raises`` names the tails that raise on every call. When
    ``cleanup_raises`` is set, the kill-session after the failing step raises
    too, while the first kill-session still answers normally.
    """

    raises: frozenset[tuple[str, ...]] = frozenset()
    cleanup_raises: bool = False
    raised: list[TmuxError] = field(default_factory=list)

    def __call__(self, argv: Sequence[str], timeout: float) -> Completed:
        done = super().__call__(argv, timeout)
        tail = tail_of(argv)
        if tail in self.raises:
            error = TmuxError(f"tmux timed out after {timeout}s")
            self.raised.append(error)
            raise error
        if (
            self.cleanup_raises
            and tail[0] == "kill-session"
            and any(c in self.raises for c in self.calls)
        ):
            raise TmuxError(f"tmux timed out after {timeout}s")
        return done


@pytest.mark.parametrize("cleanup_raises", [False, True])
@pytest.mark.parametrize(
    "failing",
    [
        ("new-session", "-d", "-t", "%7", "-s", "ws-p7"),
        ("select-window", "-t", "=ws-p7:@3"),
    ],
)
def test_open_group_cleans_up_when_a_step_raises(
    failing: tuple[str, ...], cleanup_raises: bool
) -> None:
    kill = ("kill-session", "-t", "=ws-p7")
    fake = RaisingRunner(raises=frozenset({failing}), cleanup_raises=cleanup_raises)
    t, _ = make(fake)
    with pytest.raises(TmuxError) as raised:
        t.open_group("%7", "@3")
    assert len(fake.raised) == 1
    assert raised.value is fake.raised[0]
    assert fake.calls[0] == kill
    assert fake.calls[-1] == kill
    assert fake.calls.index(failing) == len(fake.calls) - 2
    assert fake.calls.count(("select-window", "-t", "=ws-p7:@3")) <= 1
    assert fake.calls.count(kill) == 2


@pytest.mark.parametrize("pane", BAD_PANES)
def test_open_group_refuses_a_bad_pane_without_running_tmux(pane: str) -> None:
    t, fake = make()
    with pytest.raises(CommandRefused):
        t.open_group(pane, "@3")
    assert fake.calls == []


def test_select_group_window() -> None:
    t, fake = make()
    t.select_group_window("ws-p7", "@3")
    assert fake.calls == [("select-window", "-t", "=ws-p7:@3")]
    bad = Completed(1, b"", b"secret\n")
    t, fake = make(FakeRunner({("select-window", "-t", "=ws-p7:@3"): bad}))
    with pytest.raises(TmuxError) as raised:
        t.select_group_window("ws-p7", "@3")
    assert "secret" not in str(raised.value)


@pytest.mark.parametrize(("code", "result"), [(0, True), (1, False), (2, False)])
def test_kill_group_reports_without_raising(code: int, result: bool) -> None:
    answer = Completed(code, b"", b"can't find session: ws-p7\n")
    t, fake = make(FakeRunner({("kill-session", "-t", "=ws-p7"): answer}))
    assert t.kill_group("ws-p7") is result
    assert fake.calls == [("kill-session", "-t", "=ws-p7")]


def test_kill_group_passes_on_a_tmux_that_cannot_run() -> None:
    def broken(argv: Sequence[str], timeout: float) -> Completed:
        raise TmuxError("tmux could not start")

    t = Tmux(Path(TMUX), Path(SOCKET), broken)
    assert t.kill_group("ws-p7") is False


@pytest.mark.parametrize("name", BAD_GROUPS)
def test_group_commands_refuse_a_bad_name_without_running_tmux(name: str) -> None:
    t, fake = make()
    with pytest.raises(CommandRefused):
        t.kill_group(name)
    with pytest.raises(CommandRefused):
        t.select_group_window(name, "@3")
    with pytest.raises(CommandRefused):
        t.attach_argv(name)
    assert fake.calls == []
