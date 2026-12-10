"""The workspace server's application: shared state, contract data, terminal list.

Technical design 4.15, ADR 0057, ADR 0058 (m-ws-app). It answers hello with the
state snapshot or the missed events, applies layout changes, broadcasts state
events, passes on the contract relay's data and lists the terminals of the
dedicated tmux socket. Terminal messages are wired by m-ws-wire.
"""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

from rota.workspace import contract, server, state, tmux

TERMINAL_POLL: Final = 1.0


class PaneLister(Protocol):
    def list_panes(self) -> list[tmux.PaneEntry]: ...


class LockSource(Protocol):
    def locked(self) -> bool: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class AppConfig:
    tmux: Path
    tmux_socket: Path
    relay_socket: Path
    state_dir: Path


class WorkspaceApp:
    def __init__(
        self,
        workspace: state.Workspace,
        view: contract.ContractView,
        panes: PaneLister,
        lock: LockSource,
    ) -> None:
        raise NotImplementedError

    def on_hello(self, client: server.Client, hello: server.Hello) -> server.Welcome:
        raise NotImplementedError

    def on_message(self, client: server.Client, message: dict[str, object]) -> None:
        raise NotImplementedError

    def on_close(self, client: server.Client) -> None:
        raise NotImplementedError

    def on_contract(self, changes: list[contract.Change]) -> None:
        raise NotImplementedError

    def terminals(self) -> dict[str, list[dict[str, object]]]:
        raise NotImplementedError

    def refresh_terminals(self) -> None:
        raise NotImplementedError

    def check_lock(self) -> None:
        raise NotImplementedError

    def tick(self) -> None:
        raise NotImplementedError

    async def run(self, stop: asyncio.Event, *, every: float = TERMINAL_POLL) -> None:
        raise NotImplementedError


def build(config: AppConfig) -> tuple[WorkspaceApp, contract.ContractView]:
    """The application and its contract view for one server start."""
    raise NotImplementedError
