"""The recorded tmux socket in rota.resume, rota.session and doctor (m-open-socket).

ADR 0058: the automatic resume, the session restore and the doctor main pane
check use the socket that terminal.json names.
"""
# ruff: noqa: F811 - fixtures imported from test_upgrade are used as parameters

import inspect
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

import pytest

from rota import doctor, service, upgrade
from rota.terminal import PaneRecord, TmuxTerminal, record_path, save_record
from test_upgrade import NOW, World, conn, isolated_git, repos, rota_home, world  # noqa: F401
from test_upgrade_resume import (
    FORMAT,
    TMUX,
    SessionRunner,
    make_due,
    session_env,
)

SOCKET = "/run/rota/tmux/workspace.sock"


@dataclass
class SocketRunner:
    """Strips one -S <socket> after tmux before answering, and keeps the raw argv."""

    inner: SessionRunner
    raw: list[list[str]]

    def __call__(
        self, args: Sequence[str], *, timeout: float, input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        args = list(args)
        if args[0] == str(TMUX):
            self.raw.append(args)
            if args[1:3] == ["-S", SOCKET]:
                args = [args[0], *args[3:]]
        return self.inner(args, timeout=timeout, input=input)


def test_resume_asks_the_recorded_socket(world: World) -> None:
    sessions = SessionRunner(inner=world.runner)
    make_due(world, sessions, "sample", "%3")
    root = world.rota_home / "sample"
    save_record(record_path(root), PaneRecord("rota-sample", "%3", ("%90",), SOCKET))
    raw: list[list[str]] = []
    runner = SocketRunner(inner=sessions, raw=raw)
    env = replace(session_env(world, sessions, "sample"), run=runner)
    due = upgrade.resume_due(
        world.conn,
        env,
        "sample",
        installed_at=NOW - timedelta(minutes=50),
        rules_at=None,
        now=NOW,
    )
    assert raw[0] == [
        str(TMUX),
        "-S",
        SOCKET,
        "display-message",
        "-p",
        "-t",
        "%3",
        FORMAT,
    ]
    assert due is True


def test_resume_without_a_recorded_socket_asks_the_default_socket(
    world: World,
) -> None:
    sessions = SessionRunner(inner=world.runner)
    make_due(world, sessions, "sample", "%3")
    raw: list[list[str]] = []
    runner = SocketRunner(inner=sessions, raw=raw)
    env = replace(session_env(world, sessions, "sample"), run=runner)
    assert upgrade.resume_due(
        world.conn,
        env,
        "sample",
        installed_at=NOW - timedelta(minutes=50),
        rules_at=None,
        now=NOW,
    )
    assert raw[0] == [str(TMUX), "display-message", "-p", "-t", "%3", FORMAT]


@pytest.mark.parametrize(
    "function", [service.restore, doctor.run_doctor], ids=["restore", "doctor"]
)
def test_the_default_terminal_factory_follows_the_record(function: object) -> None:
    default = inspect.signature(function).parameters["terminal"].default  # type: ignore[arg-type]
    assert default == TmuxTerminal.from_record


def test_restore_probes_the_recorded_socket(tmp_path: Path) -> None:
    rota_home = tmp_path / "runtime"
    save_record(
        record_path(rota_home / "sample"), PaneRecord("rota-sample", "%1", (), SOCKET)
    )
    calls: list[list[str]] = []

    def tmux_runner(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    def factory(session: str, record: Path) -> TmuxTerminal:
        return TmuxTerminal.from_record(session, record, runner=tmux_runner)

    report = service.restore(
        ["sample"],
        rota=Path("/opt/rota"),
        rota_home=rota_home,
        terminal=factory,
    )
    assert report.already_open == ("sample",)
    assert calls == [["tmux", "-S", SOCKET, "has-session", "-t", "=rota-sample"]]
