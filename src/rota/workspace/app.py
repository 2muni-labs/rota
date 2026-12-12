"""The workspace server's application: shared state, contract data, terminal list.

Technical design 4.15, ADR 0057, ADR 0058 (m-ws-app). It answers hello with the
state snapshot or the missed events, applies layout changes, broadcasts state
events, passes on the contract relay's data and lists the terminals of the
dedicated tmux socket. The terminal messages reach one pane terminal and one
InstanceInput per open session instance (m-ws-wire).
"""

import asyncio
import re
from collections.abc import Callable, Hashable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

from rota.workspace import contract, server, state, terminal, tmux
from rota.workspace import input as input_lock

TERMINAL_POLL: Final = 1.0


class PaneLister(Protocol):
    def list_panes(self) -> list[tmux.PaneEntry]: ...
    def kill_group(self, name: str) -> bool: ...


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
    @property
    def group(self) -> str | None: ...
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
        self._tmux = tmux

    def verify(self) -> None:
        self._tmux.verify()

    def terminal(
        self,
        pane_id: str,
        *,
        send: Callable[[list[terminal.Send]], None],
        access: terminal.Access,
    ) -> terminal.PaneTerminal:
        return terminal.PaneTerminal(
            self._tmux,
            pane_id,
            send=send,
            loop=asyncio.get_running_loop(),
            access=access,
        )


class _NoAudit:
    """Stands in when the application has no audit log: input stays locked."""

    failed: Final = True

    def record(self, entry: Mapping[str, object]) -> None:
        return None


@dataclass(eq=False)
class _Open:
    """One open session instance and the connections subscribed to it."""

    terminal: PaneLike
    input: input_lock.InstanceInput
    subscribers: set[int] = field(default_factory=set)


class _Malformed(ValueError):
    """A terminal message whose fields do not match the schema."""


_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_REQUEST_ID: Final = re.compile(r"[A-Za-z0-9._:-]{1,64}")
# Required fields, then optional fields, of each terminal message.
_FIELDS: Final[dict[str, tuple[frozenset[str], frozenset[str]]]] = {
    "term_open": (frozenset({"type", "panel_id", "instance"}), frozenset({"resume"})),
    "term_ack": (frozenset({"type", "instance", "out_gen", "applied"}), frozenset()),
    "term_input": (
        frozenset({"type", "instance", "owner_gen", "seq", "data"}),
        frozenset(),
    ),
    "term_resize": (
        frozenset({"type", "instance", "owner_gen", "seq", "cols", "rows"}),
        frozenset(),
    ),
    "term_take": (frozenset({"type", "instance", "request_id"}), frozenset()),
    "term_close": (frozenset({"type", "instance"}), frozenset()),
}


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_id(value: object, pattern: re.Pattern[str], name: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise _Malformed(f"{name} is not valid")
    return value


def _check_count(value: object, minimum: int, name: str) -> int:
    if not _is_int(value) or value < minimum:  # type: ignore[operator]
        raise _Malformed(f"{name} must be an integer of at least {minimum}")
    return value  # type: ignore[return-value]


def _check_fields(kind: str, message: Mapping[str, object]) -> str:
    """The instance of a well-formed terminal message; _Malformed otherwise."""
    required, optional = _FIELDS[kind]
    keys = set(message)
    if not required <= keys or not keys <= required | optional:
        raise _Malformed(f"{kind} fields do not match the schema")
    instance = _check_id(message["instance"], _ID, "instance")
    if kind == "term_open":
        _check_id(message["panel_id"], _ID, "panel_id")
        if "resume" in message:
            resume = message["resume"]
            if not isinstance(resume, dict) or set(resume) != {"out_gen", "cursor"}:
                raise _Malformed("resume must hold exactly out_gen and cursor")
            _check_count(resume["out_gen"], 1, "out_gen")
            _check_count(resume["cursor"], 0, "cursor")
    elif kind == "term_ack":
        _check_count(message["out_gen"], 1, "out_gen")
        _check_count(message["applied"], 0, "applied")
    elif kind == "term_take":
        _check_id(message["request_id"], _REQUEST_ID, "request_id")
    return instance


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
        # instance -> the pane it was listed with in the last listing.
        self._listed: dict[str, tmux.PaneEntry] = {}
        self._open: dict[str, _Open] = {}
        # The tmux server_pid whose configuration was last verified.
        self._verified: int | None = None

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
        elif isinstance(kind, str) and kind in _TERMINAL_MESSAGES:
            self._on_terminal(client, kind, message)
        else:
            client.send(server.error_message("bad_message", "not supported"))

    def open_instances(self) -> list[str]:
        return sorted(self._open)

    def on_close(self, client: server.Client) -> None:
        self._clients.pop(client.conn_gen, None)
        for instance in [
            instance
            for instance, opened in self._open.items()
            if client.conn_gen in opened.subscribers
        ]:
            self._unsubscribe(instance, client.conn_gen)

    # --- terminal messages ----------------------------------------------------

    def _deliver(self, sends: list[terminal.Send]) -> None:
        for item in sends:
            client = self._clients.get(item.key)  # type: ignore[call-overload]
            if client is None or client.ended:
                continue
            if isinstance(item.item, bytes):
                client.send_binary(item.item)
            else:
                client.send(item.item)

    def _on_terminal(
        self, client: server.Client, kind: str, message: dict[str, object]
    ) -> None:
        try:
            instance = _check_fields(kind, message)
        except _Malformed as exc:
            client.send(server.error_message("bad_message", str(exc)))
            return
        if kind == "term_open":
            self._term_open(client, instance, message)
            return
        opened = self._open.get(instance)
        if opened is None or client.conn_gen not in opened.subscribers:
            client.send(
                server.error_message("instance_unknown", "the instance is not open")
            )
            return
        key = client.conn_gen
        if kind == "term_ack":
            opened.terminal.ack(key, message["out_gen"], message["applied"])  # type: ignore[arg-type]
        elif kind in ("term_input", "term_resize"):
            self._submit(client, kind, opened, message)
        elif kind == "term_take":
            self._take(client, opened, message["request_id"])  # type: ignore[arg-type]
        else:
            self._unsubscribe(instance, key)

    def _term_open(
        self, client: server.Client, instance: str, message: dict[str, object]
    ) -> None:
        self.refresh_terminals()
        pane = self._listed.get(instance)
        if pane is None:
            client.send(
                server.error_message(
                    "instance_unknown", "the instance is not in the terminal list"
                )
            )
            return
        opened = self._open.get(instance)
        if opened is None:
            opened = self._start(instance, pane)
            if opened is None:
                client.send(
                    server.error_message(
                        "terminal_unavailable", "the terminal cannot be opened"
                    )
                )
                return
            self._open[instance] = opened
        key = client.conn_gen
        first = key not in opened.subscribers
        if first:
            device = client.device
            opened.input.attach(
                input_lock.Conn(key, key, device.stable_id, device.name, device.access)
            )
            opened.subscribers.add(key)
        resume_field = message.get("resume")
        resume: tuple[int, int] | None = None
        if isinstance(resume_field, dict):
            resume = (resume_field["out_gen"], resume_field["cursor"])
        try:
            opened.terminal.open(key, message["panel_id"], resume)  # type: ignore[arg-type]
        except terminal.SessionFull:
            client.send(
                server.error_message("terminal_unavailable", "the terminal is full")
            )
            if first:
                self._unsubscribe(instance, key, close=False)

    def _start(self, instance: str, pane: tmux.PaneEntry) -> _Open | None:
        """A started terminal for a listed pane, or None when it is unavailable."""
        host = self._host
        if host is None or len(self._open) >= terminal.MAX_SESSIONS:
            return None
        if pane.server_pid != self._verified:
            try:
                host.verify()
            except tmux.TmuxError:
                return None
            self._verified = pane.server_pid
        holder: list[PaneLike] = []
        audit = self._audit if self._audit is not None else _NoAudit()
        instance_input = input_lock.InstanceInput(
            instance,
            pane.window_id,
            lock=self._lock,  # type: ignore[arg-type]
            audit=audit,  # type: ignore[arg-type]
            write=lambda data: holder[0].write(data),
            resize=lambda cols, rows: holder[0].resize(cols, rows),
        )
        pane_terminal = host.terminal(
            pane.pane_id, send=self._deliver, access=instance_input
        )
        holder.append(pane_terminal)
        try:
            session = pane_terminal.start()
        except tmux.TmuxError:
            pane_terminal.stop()
            return None
        if session.instance != instance:
            pane_terminal.stop()
            return None
        if not session.alive:
            instance_input.end()
        return _Open(pane_terminal, instance_input)

    def _unsubscribe(self, instance: str, key: int, *, close: bool = True) -> None:
        opened = self._open.get(instance)
        if opened is None:
            return
        opened.subscribers.discard(key)
        if close:
            opened.terminal.close(key)
        released = opened.input.detach(key)
        if opened.subscribers:
            if released:
                self._deliver(opened.terminal.session.status())
            return
        opened.terminal.stop()
        del self._open[instance]

    def _audit_failed(self) -> bool:
        return self._audit is not None and self._audit.failed

    def _submit(
        self,
        client: server.Client,
        kind: str,
        opened: _Open,
        message: dict[str, object],
    ) -> None:
        key = client.conn_gen
        failed_before = self._audit_failed()
        state_now = opened.terminal.session.input_state(key)
        try:
            if kind == "term_input":
                reply = opened.input.submit_input(key, message, state_now)
            else:
                reply = opened.input.submit_resize(key, message, state_now)
        except input_lock.BadInput as exc:
            client.send(server.error_message("bad_message", str(exc)))
            return
        client.send(reply)
        if not failed_before and self._audit_failed():
            self._send_all_statuses()

    def _take(self, client: server.Client, opened: _Open, request_id: str) -> None:
        key = client.conn_gen
        session = opened.terminal.session
        if opened.input.take(key):
            statuses = session.status()
            answered = False
            for index, item in enumerate(statuses):
                if item.key == key and isinstance(item.item, dict):
                    statuses[index] = terminal.Send(
                        key, {**item.item, "request_id": request_id}
                    )
                    answered = True
            if not answered:
                statuses.append(self._status_for(opened, key, request_id))
            self._deliver(statuses)
        else:
            self._deliver([self._status_for(opened, key, request_id)])

    def _status_for(self, opened: _Open, key: int, request_id: str) -> terminal.Send:
        session = opened.terminal.session
        message: dict[str, object] = {
            "type": "term_status",
            "instance": session.instance,
            "alive": session.alive,
            "cols": session.cols,
            "rows": session.rows,
            "owner": opened.input.owner(key),
            "input": session.input_state(key),
        }
        if not session.alive:
            message["ended_at"] = session.ended_at
        message["request_id"] = request_id
        return terminal.Send(key, message)

    def _send_all_statuses(self) -> None:
        for opened in list(self._open.values()):
            self._deliver(opened.terminal.session.status())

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
        panes: dict[str, tmux.PaneEntry] = {}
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
            panes[instance] = pane
            listed.setdefault(target, []).append(
                {
                    "instance": instance,
                    "target": target,
                    "label": pane.window_name,
                    "dead": pane.dead,
                }
            )
        self._listed = panes
        present = {(pane.server_pid, pane.window_id, pane.pane_id) for pane in entries}
        self._alive = {
            key: instance for key, instance in self._alive.items() if key in present
        }
        return listed

    def _sweep_groups(self, entries: list[tmux.PaneEntry]) -> None:
        """Kill grouped sessions no open instance uses or whose pane left rota-*."""
        groups = list(
            dict.fromkeys(
                pane.session
                for pane in entries
                if tmux.GROUP_NAME.fullmatch(pane.session) is not None
            )
        )
        if not groups:
            return
        kept = {opened.terminal.group for opened in self._open.values()}
        in_rota = {
            pane.pane_id for pane in entries if pane.session.startswith(_SESSION_PREFIX)
        }
        for name in groups:
            if name not in kept or "%" + name[len("ws-p") :] not in in_rota:
                self._panes.kill_group(name)

    def refresh_terminals(self) -> None:
        try:
            entries = self._panes.list_panes()
        except tmux.TmuxError:
            return
        listed = self._list(entries)
        self._sweep_groups(entries)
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
            self._send_all_statuses()

    def tick(self) -> None:
        self.refresh_terminals()
        for opened in list(self._open.values()):
            opened.terminal.tick()
            if not opened.terminal.session.alive:
                opened.input.end()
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
    audit = input_lock.AuditLog(config.state_dir / input_lock.AUDIT_DIR)
    return (
        WorkspaceApp(workspace, view, panes, lock, host=TmuxHost(panes), audit=audit),
        view,
    )
