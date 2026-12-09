"""tmux on the workspace's own socket, limited to a fixed command list (m-ws-tmux).

Every tmux command the workspace server sends is built here and checked
against a fixed list before it runs: the setup of the dedicated socket (key
tables cleared, a default command that is not a shell), the identity of a pane,
the manual window size, the owner's resize, and the argv of the client that
terminal.py attaches through a pty. Anything else, such as capture-pane,
refresh-client, send-keys or new-window, is refused (W-M9, security design
chapter 4, technical design 4.15).
"""

import re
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
MAX_SIZE = 1000
COMMAND_TIMEOUT = 5.0
WINDOW_ID = re.compile(r"@(0|[1-9][0-9]{0,8})")
PANE_ID = re.compile(r"%(0|[1-9][0-9]{0,8})")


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


def run_subprocess(argv: Sequence[str], timeout: float) -> Completed:
    raise NotImplementedError


def check_argv(argv: Sequence[str], *, tmux: str, socket: str) -> None:
    raise NotImplementedError


class Tmux:
    """The tmux commands of the workspace, on one dedicated socket."""

    def __init__(
        self, tmux: Path, socket: Path, runner: Runner = run_subprocess
    ) -> None:
        raise NotImplementedError

    def setup(self) -> None:
        raise NotImplementedError

    def verify(self) -> None:
        raise NotImplementedError

    def identify(self, pane_id: str) -> PaneIdentity:
        raise NotImplementedError

    def set_window_manual(self, window_id: str) -> None:
        raise NotImplementedError

    def resize_window(self, window_id: str, cols: int, rows: int) -> None:
        raise NotImplementedError

    def attach_argv(self, window_id: str) -> list[str]:
        raise NotImplementedError


__all__ = [
    "COMMAND_TIMEOUT",
    "GLOBAL_OPTIONS",
    "IDENTITY_FORMAT",
    "MAX_SIZE",
    "PANE_ID",
    "SETUP_KEY_TABLES",
    "WINDOW_ID",
    "CommandRefused",
    "Completed",
    "PaneIdentity",
    "Runner",
    "Tmux",
    "TmuxError",
    "TmuxSetupError",
    "check_argv",
    "run_subprocess",
]
