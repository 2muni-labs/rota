"""tmux backend. Every call goes through an injected runner, never a shell."""

import shlex
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Final

from rota.terminal.base import (
    MainPaneStatus,
    PaneRecord,
    SessionProbe,
    TerminalError,
    _record_lock,
    _valid_pane,
    load_record,
    save_record,
)

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
NOTICE_SUBMIT_DELAY_SEC: Final = 1.0
WORKSPACE_TMUX_CONF: Final = Path(__file__).with_name("workspace.tmux.conf")


def run_tmux(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv), capture_output=True, text=True, check=False, timeout=10
    )


class TmuxTerminal:
    def __init__(
        self,
        session: str,
        record: Path,
        *,
        runner: Runner = run_tmux,
        tmux: str = "tmux",
        socket: Path | None = None,
        config_file: Path | None = None,
    ) -> None:
        self.session = session
        self.record = record
        self.runner = runner
        self.tmux = tmux
        self.socket = socket
        self.config_file = config_file

    @classmethod
    def from_record(
        cls,
        session: str,
        record: Path,
        *,
        runner: Runner = run_tmux,
        tmux: str = "tmux",
    ) -> TmuxTerminal:
        """An adapter on the socket the terminal record names (ADR 0058)."""
        try:
            loaded = load_record(record)
        except TerminalError:
            loaded = None
        socket = None
        if loaded is not None and loaded.session == session and loaded.socket:
            socket = Path(loaded.socket)
        return cls(session, record, runner=runner, tmux=tmux, socket=socket)

    @property
    def _socket_name(self) -> str | None:
        """The socket as the terminal record stores it."""
        return None if self.socket is None else str(self.socket)

    def _argv(self, args: Sequence[str]) -> list[str]:
        argv = [self.tmux]
        if self.config_file is not None:
            argv.extend(["-f", str(self.config_file)])
        if self.socket is not None:
            argv.extend(["-S", str(self.socket)])
        return [*argv, *args]

    def _run(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        try:
            result = self.runner(self._argv(args))
        except (OSError, subprocess.SubprocessError) as exc:
            raise TerminalError(f"tmux call failed: {exc}") from exc
        if result.returncode != 0:
            raise TerminalError(f"tmux {args[0]} failed: {result.stderr}")
        return result

    def _new_pane(self, args: Sequence[str]) -> str:
        result = self._run(args)
        lines = result.stdout.splitlines()
        if len(lines) != 1 or not _valid_pane(lines[0]):
            raise TerminalError(f"tmux returned an invalid pane id: {result.stderr}")
        return lines[0]

    def _load(self) -> PaneRecord:
        record = load_record(self.record)
        if record is None or record.session != self.session:
            raise TerminalError("No terminal record for this session")
        if record.socket != self._socket_name:
            raise TerminalError("Terminal record is for another tmux socket")
        return record

    def _require_created(self, record: PaneRecord, pane: str) -> None:
        if pane == record.main_pane or pane not in record.created:
            raise TerminalError("Pane is not an owned non-main pane")

    def has_session(self) -> bool:
        try:
            argv = self._argv(["has-session", "-t", f"={self.session}"])
            return self.runner(argv).returncode == 0
        except OSError, subprocess.SubprocessError:
            return False

    def probe_session(self) -> SessionProbe:
        try:
            argv = self._argv(["has-session", "-t", f"={self.session}"])
            result = self.runner(argv)
        except OSError, subprocess.SubprocessError:
            return SessionProbe.UNAVAILABLE
        if result.returncode == 0:
            return SessionProbe.PRESENT
        if result.returncode == 1:
            return SessionProbe.ABSENT
        return SessionProbe.UNAVAILABLE

    def open_session(
        self,
        *,
        cwd: Path,
        env: Mapping[str, str],
        command: Sequence[str],
        window_name: str | None = None,
    ) -> str:
        if not command:
            raise TerminalError("Session command must not be empty")
        args = ["new-session", "-d", "-s", self.session]
        if window_name is not None:
            args.extend(["-n", window_name])
        args.extend(["-c", str(cwd)])
        for key, value in env.items():
            args.extend(["-e", f"{key}={value}"])
        args.extend(["-P", "-F", "#{pane_id}", *command])
        with _record_lock(self.record):
            pane = self._new_pane(args)
            record = PaneRecord(self.session, pane, socket=self._socket_name)
            save_record(self.record, record)
        return pane

    def respawn_main(
        self, *, cwd: Path, env: Mapping[str, str], command: Sequence[str]
    ) -> str:
        """Restart the recorded main pane with a new command, keeping its id."""
        if not command:
            raise TerminalError("Session command must not be empty")
        with _record_lock(self.record):
            record = self._load()
            args = ["respawn-pane", "-k", "-t", record.main_pane, "-c", str(cwd)]
            for key, value in env.items():
                args.extend(["-e", f"{key}={value}"])
            self._run([*args, *command])
        return record.main_pane

    def attach_argv(self, env: Mapping[str, str]) -> list[str]:
        # switch-client cannot cross to the server of another socket.
        switch = self.socket is None and "TMUX" in env
        action = "switch-client" if switch else "attach-session"
        return self._argv([action, "-t", f"={self.session}"])

    def terminal_split(
        self,
        command: Sequence[str],
        *,
        target: str | None = None,
        vertical: bool = False,
        percent: int | None = None,
    ) -> str:
        with _record_lock(self.record):
            record = self._load()
            destination = record.main_pane if target is None else target
            if destination != record.main_pane and destination not in record.created:
                raise TerminalError("Split target is not a recorded pane")
            args = ["split-window", "-d", "-t", destination, "-v" if vertical else "-h"]
            if percent is not None:
                args.extend(["-l", f"{percent}%"])
            args.extend(["-P", "-F", "#{pane_id}", *command])
            pane = self._new_pane(args)
            save_record(self.record, replace(record, created=(*record.created, pane)))
        return pane

    def terminal_open_tab(self, command: Sequence[str], *, name: str) -> str:
        with _record_lock(self.record):
            record = self._load()
            pane = self._new_pane(
                [
                    "new-window",
                    "-d",
                    "-t",
                    f"={self.session}:",
                    "-n",
                    name,
                    "-P",
                    "-F",
                    "#{pane_id}",
                    *command,
                ]
            )
            save_record(self.record, replace(record, created=(*record.created, pane)))
        return pane

    def terminal_send(self, pane: str, text: str) -> None:
        with _record_lock(self.record):
            record = self._load()
            self._require_created(record, pane)
            self._run(["send-keys", "-t", pane, "-l", text])
            self._run(["send-keys", "-t", pane, "Enter"])

    def paste_main(
        self,
        text: str,
        *,
        buffer: str,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Paste text into the main pane, then submit it after a second."""
        with _record_lock(self.record):
            pane = self._load().main_pane
            result = self._run(
                [
                    "list-panes",
                    "-s",
                    "-t",
                    f"={self.session}",
                    "-F",
                    "#{pane_id}|#{pane_dead}",
                ]
            )
            if f"{pane}|0" not in result.stdout.splitlines():
                raise TerminalError("Recorded main pane is missing or dead")
            self._run(["set-buffer", "-b", buffer, "--", text])
            self._run(["paste-buffer", "-p", "-d", "-b", buffer, "-t", pane])
            sleep(NOTICE_SUBMIT_DELAY_SEC)
            self._run(["send-keys", "-t", pane, "Enter"])

    def close_pane(self, pane: str) -> None:
        with _record_lock(self.record):
            record = self._load()
            self._require_created(record, pane)
            self._run(["kill-pane", "-t", pane])
            save_record(
                self.record,
                replace(record, created=tuple(p for p in record.created if p != pane)),
            )

    def live_panes(self) -> frozenset[str]:
        result = self._run(
            ["list-panes", "-s", "-t", f"={self.session}", "-F", "#{pane_id}"]
        )
        return frozenset(result.stdout.splitlines())

    def main_pane_status(self, claude: Path | str) -> MainPaneStatus:
        try:
            record = self._load()
        except TerminalError:
            return MainPaneStatus.NO_RECORD
        probe = self.probe_session()
        if probe is SessionProbe.ABSENT:
            return MainPaneStatus.NO_SESSION
        if probe is SessionProbe.UNAVAILABLE:
            return MainPaneStatus.UNAVAILABLE
        try:
            result = self._run(
                [
                    "list-panes",
                    "-s",
                    "-t",
                    f"={self.session}",
                    "-F",
                    "#{pane_id}|#{pane_dead}|#{pane_start_command}",
                ]
            )
        except TerminalError:
            return MainPaneStatus.UNAVAILABLE
        for line in result.stdout.splitlines():
            fields = line.split("|", 2)
            if fields[0] != record.main_pane:
                continue
            if len(fields) != 3:
                return MainPaneStatus.NOT_CLAUDE
            if fields[1] != "0":
                return MainPaneStatus.PANE_DEAD
            try:
                command = shlex.split(fields[2])
            except ValueError:
                return MainPaneStatus.NOT_CLAUDE
            if not command or command[0] != str(claude):
                return MainPaneStatus.NOT_CLAUDE
            return MainPaneStatus.ALIVE
        return MainPaneStatus.PANE_GONE
