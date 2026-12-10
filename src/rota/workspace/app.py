"""The workspace server's application: shared state, contract data, terminal list.

Technical design 4.15, ADR 0057, ADR 0058 (m-ws-app). It answers hello with the
state snapshot or the missed events, applies layout changes, broadcasts state
events, passes on the contract relay's data and lists the terminals of the
dedicated tmux socket. Terminal messages are wired by m-ws-wire.
"""

import asyncio
from collections.abc import Callable, Hashable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

from rota.workspace import contract, server, state, terminal, tmux
from rota.workspace import input as input_lock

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


_TERMINAL_MESSAGES: Final = frozenset(
    {"term_open", "term_ack", "term_input", "term_resize", "term_take", "term_close"}
)
_SESSION_PREFIX: Final = "rota-"

type _PaneKey = tuple[int, str, str]
type _Terminals = dict[str, list[dict[str, object]]]


def _instance(server_pid: int, window_id: str, pane_id: str, end: str) -> str:
    return f"i-{server_pid}-{window_id.lstrip('@')}-{pane_id.lstrip('%')}-{end}"


class PaneLike(Protocol):
    @property
    def session(self) -> terminal.Session: ...
    def start(self) -> terminal.Session: ...
    def open(
        self, key: Hashable, panel_id: str, resume: tuple[int, int] | None
    ) -> None: ...
    def ack(self, key: Hashable, out_gen: int, applied: int) -> None: ...
    def close(self, key: Hashable) -> None: ...
    def resize(self, cols: int, rows: int) -> None: ...
    def write(self, data: bytes) -> int: ...
    def tick(self) -> None: ...
    def stop(self) -> None: ...


class TerminalHost(Protocol):
    def verify(self) -> None: ...
    def terminal(
        self,
        pane_id: str,
        *,
        send: Callable[[list[terminal.Send]], None],
        access: terminal.Access,
    ) -> PaneLike: ...


class TmuxHost:
    """Pane terminals on the dedicated tmux socket."""

    def __init__(self, tmux: tmux.Tmux) -> None:
        raise NotImplementedError

    def verify(self) -> None:
        raise NotImplementedError

    def terminal(
        self,
        pane_id: str,
        *,
        send: Callable[[list[terminal.Send]], None],
        access: terminal.Access,
    ) -> terminal.PaneTerminal:
        raise NotImplementedError


class WorkspaceApp:
    def __init__(
        self,
        workspace: state.Workspace,
        view: contract.ContractView,
        panes: PaneLister,
        lock: LockSource,
        *,
        host: TerminalHost | None = None,
        audit: input_lock.AuditLog | None = None,
    ) -> None:
        self._host = host
        self._audit = audit
        self._workspace = workspace
        self._view = view
        self._panes = panes
        self._lock = lock
        self._clients: dict[int, server.Client] = {}
        self._terminals: _Terminals = {}
        # (server_pid, window_id, pane_id) -> the instance of the live pane seen.
        self._alive: dict[_PaneKey, str] = {}

    # --- connections ----------------------------------------------------------

    def on_hello(self, client: server.Client, hello: server.Hello) -> server.Welcome:
        self.refresh_terminals()
        events, follow = self._workspace.resume(hello.events)
        messages: list[dict[str, object]] = []
        for message in follow:
            if message.get("type") == "snapshot":
                message = {**message, "terminals": self.terminals()}
            messages.append(message)
        messages.append(self._contract_snapshot())
        self._clients[client.conn_gen] = client
        return server.Welcome(
            input_locked=self._workspace.input_locked,
            events=events,
            follow=tuple(messages),
        )

    def on_message(self, client: server.Client, message: dict[str, object]) -> None:
        kind = message.get("type")
        if kind == "snapshot_request":
            self.refresh_terminals()
            client.send({**self._workspace.snapshot(), "terminals": self.terminals()})
        elif kind == "layout_change":
            try:
                reply, event = self._workspace.apply(
                    message,
                    conn_gen=client.conn_gen,
                    can_write=client.device.access == "input",
                )
            except state.SaveError:
                return
            client.send(reply)
            if event is not None:
                self._broadcast(event)
        elif kind in _TERMINAL_MESSAGES:
            client.send(server.error_message("bad_message", "not supported yet"))
        else:
            client.send(server.error_message("bad_message", "not supported"))

    def open_instances(self) -> list[str]:
        raise NotImplementedError

    def on_close(self, client: server.Client) -> None:
        self._clients.pop(client.conn_gen, None)

    def _broadcast(self, message: dict[str, object]) -> None:
        for client in list(self._clients.values()):
            if not client.ended:
                client.send(message)

    # --- contract data --------------------------------------------------------

    def _contract_snapshot(self) -> dict[str, object]:
        held = self._view.state()
        return {
            "type": "contract_snapshot",
            **{
                name: held[name]
                for name in (
                    "connected",
                    "stale_since",
                    "disabled",
                    "items",
                    "events",
                    "cursor",
                )
            },
        }

    def on_contract(self, changes: list[contract.Change]) -> None:
        if not changes:
            return
        self._broadcast(
            {
                "type": "contract",
                "changes": [
                    {"kind": change.kind, "key": change.key, "data": change.data}
                    for change in changes
                ],
            }
        )
        if any(change.kind == "roadmap" for change in changes):
            self.refresh_terminals()

    # --- terminals ------------------------------------------------------------

    def terminals(self) -> _Terminals:
        return deepcopy(self._terminals)

    def _targets(self) -> set[str]:
        items = self._view.state()["items"]
        roadmap = items.get("roadmap", {}) if isinstance(items, dict) else {}
        return set(roadmap) if isinstance(roadmap, dict) else set()

    def _list(self, entries: list[tmux.PaneEntry]) -> _Terminals:
        targets = self._targets()
        listed: _Terminals = {}
        for pane in entries:
            if not pane.session.startswith(_SESSION_PREFIX):
                continue
            target = pane.session[len(_SESSION_PREFIX) :]
            if target not in targets:
                continue
            key = (pane.server_pid, pane.window_id, pane.pane_id)
            if pane.pane_pid is not None:
                instance = _instance(*key, str(pane.pane_pid))
                if not pane.dead:
                    self._alive[key] = instance
            else:
                instance = self._alive.get(key) or _instance(*key, "ended")
            listed.setdefault(target, []).append(
                {
                    "instance": instance,
                    "target": target,
                    "label": pane.window_name,
                    "dead": pane.dead,
                }
            )
        return listed

    def refresh_terminals(self) -> None:
        try:
            entries = self._panes.list_panes()
        except tmux.TmuxError:
            return
        listed = self._list(entries)
        previous = self._terminals
        self._terminals = listed
        changed = [
            target for target in listed if previous.get(target) != listed[target]
        ] + [target for target in previous if target not in listed]
        for target in changed:
            event = self._workspace.record_terminals(
                target, deepcopy(listed.get(target, []))
            )
            self._broadcast(event)

    # --- input lock and the loop ----------------------------------------------

    def check_lock(self) -> None:
        event = self._workspace.set_input_lock(self._lock.locked())
        if event is not None:
            self._broadcast(event)

    def tick(self) -> None:
        self.refresh_terminals()
        self.check_lock()

    async def run(self, stop: asyncio.Event, *, every: float = TERMINAL_POLL) -> None:
        while not stop.is_set():
            self.tick()
            try:
                await asyncio.wait_for(stop.wait(), timeout=every)
            except TimeoutError:
                pass


def build(config: AppConfig) -> tuple[WorkspaceApp, contract.ContractView]:
    """The application and its contract view for one server start."""
    workspace = state.Workspace.load(config.state_dir / state.STATE_FILE)
    view = contract.ContractView()
    panes = tmux.Tmux(config.tmux, config.tmux_socket)
    lock = input_lock.InputLock(config.state_dir / input_lock.LOCK_NAME)
    return WorkspaceApp(workspace, view, panes, lock), view
