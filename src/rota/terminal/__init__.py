"""Terminal adapters. tmux is the only backend."""

from rota.terminal.base import (
    MainPaneStatus,
    PaneRecord,
    SessionProbe,
    TerminalError,
    ensure_socket_dir,
    load_record,
    record_path,
    save_record,
    workspace_socket,
)
from rota.terminal.tmux import WORKSPACE_TMUX_CONF, TmuxTerminal

__all__ = [
    "MainPaneStatus",
    "PaneRecord",
    "SessionProbe",
    "TerminalError",
    "TmuxTerminal",
    "WORKSPACE_TMUX_CONF",
    "ensure_socket_dir",
    "load_record",
    "record_path",
    "save_record",
    "workspace_socket",
]
