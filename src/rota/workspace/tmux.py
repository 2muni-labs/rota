"""tmux on the workspace's own socket, limited to a fixed command list (m-ws-tmux).

Every tmux command the workspace server sends is built here and checked
against a fixed list before it runs: the setup of the dedicated socket (key
tables cleared, a default command that is not a shell), the identity of a pane,
the manual window size, the owner's resize, and the argv of the client that
terminal.py attaches through a pty. Anything else, such as capture-pane,
refresh-client, send-keys or new-window, is refused (W-M9, security design
chapter 4, technical design 4.15).
"""

import os
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

SETUP_KEY_TABLES: tuple[str, ...] = ("copy-mode", "copy-mode-vi", "move", "root")
GLOBAL_OPTIONS: tuple[tuple[str, str], ...] = (
    ("default-command", "/usr/bin/false"),
    ("remain-on-exit", "on"),
    ("mouse", "off"),
)
IDENTITY_FORMAT = (
    "#{pid}\t#{window_id}\t#{pane_id}\t#{pane_pid}"
    "\t#{pane_width}\t#{pane_height}\t#{pane_dead}"
)
LIST_FORMAT = (
    "#{pid}\t#{session_name}\t#{window_id}\t#{window_name}"
    "\t#{pane_id}\t#{pane_pid}\t#{pane_dead}"
)
MAX_SIZE = 1000
COMMAND_TIMEOUT = 5.0
WINDOW_ID = re.compile(r"@(0|[1-9][0-9]{0,8})")
PANE_ID = re.compile(r"%(0|[1-9][0-9]{0,8})")
GROUP_NAME = re.compile(r"ws-p(0|[1-9][0-9]{0,8})")
_SIZE = re.compile(r"[1-9][0-9]{0,3}")
_POSITIVE = re.compile(r"[1-9][0-9]*")


class CommandRefused(Exception):
    """A tmux command outside the fixed list, or a bad target or number."""


class TmuxError(Exception):
    """tmux failed to run, exited non-zero, or answered unexpectedly."""


class TmuxSetupError(TmuxError):
    """The dedicated socket does not have the required keys and options."""


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: bytes
    stderr: bytes


Runner = Callable[[Sequence[str], float], Completed]


@dataclass(frozen=True)
class PaneIdentity:
    """What tmux reports for one pane; instance_key decides a session instance."""

    server_pid: int
    window_id: str
    pane_id: str
    pane_pid: int
    width: int
    height: int
    dead: bool

    @property
    def instance_key(self) -> tuple[int, str, str, int]:
        return (self.server_pid, self.window_id, self.pane_id, self.pane_pid)


@dataclass(frozen=True)
class PaneEntry:
    """One line of the fixed list-panes -a listing (ADR 0058)."""

    server_pid: int
    session: str
    window_id: str
    window_name: str
    pane_id: str
    pane_pid: int | None
    dead: bool

    @property
    def instance_key(self) -> tuple[int, str, str, int | None]:
        return (self.server_pid, self.window_id, self.pane_id, self.pane_pid)


def _parse_pane_line(line: str) -> PaneEntry:
    fields = line.split("\t")
    if len(fields) != 7:
        raise TmuxError("tmux list-panes answered an unexpected line")
    server_pid, session, window_id, window_name, pane_id, pane_pid, dead = fields
    if dead == "0":
        pid_ok = _POSITIVE.fullmatch(pane_pid) is not None
    elif dead == "1":
        pid_ok = pane_pid == "" or _POSITIVE.fullmatch(pane_pid) is not None
    else:
        pid_ok = False
    if (
        not pid_ok
        or _POSITIVE.fullmatch(server_pid) is None
        or session == ""
        or not _is_window(window_id)
        or not _is_pane(pane_id)
    ):
        raise TmuxError("tmux list-panes answered an unexpected line")
    return PaneEntry(
        server_pid=int(server_pid),
        session=session,
        window_id=window_id,
        window_name=window_name,
        pane_id=pane_id,
        pane_pid=int(pane_pid) if pane_pid else None,
        dead=dead == "1",
    )


def parse_pane_list(stdout: bytes) -> list[PaneEntry]:
    """Parse the output of list-panes -a -F LIST_FORMAT."""
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise TmuxError("tmux list-panes answered non-UTF-8") from None
    if text == "":
        return []
    if text.endswith("\n"):
        text = text[:-1]
    return [_parse_pane_line(line) for line in text.split("\n")]


def run_subprocess(argv: Sequence[str], timeout: float) -> Completed:
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    try:
        done = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        raise TmuxError(f"tmux timed out after {timeout}s") from None
    except OSError:
        raise TmuxError("tmux could not start") from None
    return Completed(done.returncode, done.stdout, done.stderr)


def _is_size(value: str) -> bool:
    return _SIZE.fullmatch(value) is not None and 1 <= int(value) <= MAX_SIZE


def _is_window(value: str) -> bool:
    return WINDOW_ID.fullmatch(value) is not None


def _is_pane(value: str) -> bool:
    return PANE_ID.fullmatch(value) is not None


def _is_group_target(value: str) -> bool:
    return value.startswith("=") and GROUP_NAME.fullmatch(value[1:]) is not None


def _tail_allowed(tail: tuple[str, ...]) -> bool:
    match tail:
        case ("unbind-key", "-a") | ("list-keys",):
            return True
        case ("unbind-key", "-a", "-T", table):
            return table in SETUP_KEY_TABLES
        case ("set-option", "-g", name, value):
            return (name, value) in GLOBAL_OPTIONS
        case ("show-options", "-gv", name):
            return name in dict(GLOBAL_OPTIONS)
        case ("display-message", "-p", "-t", pane, fmt):
            return _is_pane(pane) and fmt == IDENTITY_FORMAT
        case ("set-option", "-w", "-t", window, "window-size", "manual"):
            return _is_window(window)
        case ("resize-window", "-t", window, "-x", cols, "-y", rows):
            return _is_window(window) and _is_size(cols) and _is_size(rows)
        case ("new-session", "-d", "-t", pane, "-s", name):
            return _is_pane(pane) and name == "ws-p" + pane[1:]
        case ("select-window", "-t", target):
            group, sep, window = target.partition(":")
            return sep == ":" and _is_group_target(group) and _is_window(window)
        case ("attach-session", "-E", "-f", "ignore-size", "-t", target):
            return _is_group_target(target)
        case ("kill-session", "-t", target):
            return _is_group_target(target)
        case ("list-panes", "-a", "-F", fmt):
            return fmt == LIST_FORMAT
    return False


def group_name(pane_id: str) -> str:
    """ws-p<N> for pane %N; CommandRefused for a bad pane id (ADR 0059)."""
    if type(pane_id) is not str or not _is_pane(pane_id):
        raise CommandRefused("not a tmux pane id")
    return "ws-p" + pane_id[1:]


def check_argv(argv: Sequence[str], *, tmux: str, socket: str) -> None:
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise CommandRefused("tmux argv must be a sequence of strings")
    items = tuple(argv)
    if not all(type(item) is str for item in items):
        raise CommandRefused("tmux argv must be a sequence of strings")
    if items[:3] != (tmux, "-S", socket):
        raise CommandRefused("tmux argv must start with the tmux path and socket")
    if not _tail_allowed(items[3:]):
        raise CommandRefused("tmux command not in the fixed list")


class Tmux:
    """The tmux commands of the workspace, on one dedicated socket."""

    def __init__(
        self, tmux: Path, socket: Path, runner: Runner = run_subprocess
    ) -> None:
        if not Path(tmux).is_absolute() or not Path(socket).is_absolute():
            raise ValueError("tmux and socket must be absolute paths")
        self.tmux = Path(tmux)
        self.socket = Path(socket)
        self.runner = runner

    def _argv(self, *tail: str) -> list[str]:
        argv = [str(self.tmux), "-S", str(self.socket), *tail]
        check_argv(argv, tmux=str(self.tmux), socket=str(self.socket))
        return argv

    def _run(self, *tail: str) -> Completed:
        return self.runner(self._argv(*tail), COMMAND_TIMEOUT)

    def _run_ok(self, *tail: str) -> Completed:
        done = self._run(*tail)
        if done.returncode != 0:
            raise TmuxError(f"tmux {tail[0]} exited {done.returncode}")
        return done

    def setup(self) -> None:
        self._run("unbind-key", "-a")
        for table in SETUP_KEY_TABLES:
            self._run("unbind-key", "-a", "-T", table)
        for name, value in GLOBAL_OPTIONS:
            self._run_ok("set-option", "-g", name, value)
        self.verify()

    def verify(self) -> None:
        done = self._run("list-keys")
        if done.returncode != 0 or done.stdout != b"":
            raise TmuxSetupError(
                f"tmux list-keys exited {done.returncode} or listed keys"
            )
        for name, value in GLOBAL_OPTIONS:
            done = self._run("show-options", "-gv", name)
            if done.returncode != 0 or done.stdout != (value + "\n").encode():
                raise TmuxSetupError(
                    f"tmux option {name} is not set (exit {done.returncode})"
                )

    def identify(self, pane_id: str) -> PaneIdentity:
        done = self._run_ok("display-message", "-p", "-t", pane_id, IDENTITY_FORMAT)
        try:
            line = done.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise TmuxError("tmux display-message answered non-UTF-8") from None
        if line.endswith("\n"):
            line = line[:-1]
        fields = line.split("\t")
        if "\n" in line or len(fields) != 7:
            raise TmuxError("tmux display-message answered an unexpected line")
        server_pid, window_id, got_pane, pane_pid, width, height, dead = fields
        if (
            not all(
                _POSITIVE.fullmatch(n) for n in (server_pid, pane_pid, width, height)
            )
            or not _is_window(window_id)
            or got_pane != pane_id
            or dead not in ("0", "1")
        ):
            raise TmuxError("tmux display-message did not identify the pane")
        return PaneIdentity(
            server_pid=int(server_pid),
            window_id=window_id,
            pane_id=got_pane,
            pane_pid=int(pane_pid),
            width=int(width),
            height=int(height),
            dead=dead == "1",
        )

    def set_window_manual(self, window_id: str) -> None:
        self._run_ok("set-option", "-w", "-t", window_id, "window-size", "manual")

    def resize_window(self, window_id: str, cols: int, rows: int) -> None:
        for n in (cols, rows):
            if type(n) is not int or not 1 <= n <= MAX_SIZE:
                raise CommandRefused("window size out of range")
        self._run_ok("resize-window", "-t", window_id, "-x", str(cols), "-y", str(rows))

    def list_panes(self) -> list[PaneEntry]:
        """Every pane on the dedicated socket; empty while no tmux server runs."""
        done = self._run("list-panes", "-a", "-F", LIST_FORMAT)
        if done.returncode == 0:
            return parse_pane_list(done.stdout)
        err = done.stderr
        if err.startswith(b"no server running on ") or (
            err.startswith(b"error connecting to ")
            and b"(No such file or directory)" in err
        ):
            return []
        raise TmuxError(f"tmux list-panes exited {done.returncode}")

    def open_group(self, pane_id: str, window_id: str) -> str:
        """Create the instance's grouped session showing the window (ADR 0059)."""
        name = group_name(pane_id)
        new = self._argv("new-session", "-d", "-t", pane_id, "-s", name)
        select = self._argv("select-window", "-t", f"={name}:{window_id}")
        self.kill_group(name)
        for argv in (new, select):
            try:
                done = self.runner(argv, COMMAND_TIMEOUT)
            except TmuxError:
                self.kill_group(name)
                raise
            if done.returncode != 0:
                self.kill_group(name)
                raise TmuxError(f"tmux {argv[3]} exited {done.returncode}")
        return name

    def select_group_window(self, name: str, window_id: str) -> None:
        self._run_ok("select-window", "-t", f"={name}:{window_id}")

    def kill_group(self, name: str) -> bool:
        argv = self._argv("kill-session", "-t", f"={name}")
        try:
            done = self.runner(argv, COMMAND_TIMEOUT)
        except TmuxError:
            return False
        return done.returncode == 0

    def attach_argv(self, name: str) -> list[str]:
        return self._argv("attach-session", "-E", "-f", "ignore-size", "-t", f"={name}")


__all__ = [
    "COMMAND_TIMEOUT",
    "GROUP_NAME",
    "GLOBAL_OPTIONS",
    "IDENTITY_FORMAT",
    "LIST_FORMAT",
    "MAX_SIZE",
    "PANE_ID",
    "SETUP_KEY_TABLES",
    "WINDOW_ID",
    "CommandRefused",
    "Completed",
    "PaneEntry",
    "PaneIdentity",
    "Runner",
    "Tmux",
    "TmuxError",
    "TmuxSetupError",
    "check_argv",
    "group_name",
    "parse_pane_list",
    "run_subprocess",
]
