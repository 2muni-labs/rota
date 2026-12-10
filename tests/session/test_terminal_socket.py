"""The tmux socket of the terminal record and adapter (m-open-socket, ADR 0058)."""

import json
import os
import stat
from pathlib import Path

import pytest

from rota.terminal import (
    WORKSPACE_TMUX_CONF,
    MainPaneStatus,
    PaneRecord,
    TerminalError,
    TmuxTerminal,
    ensure_socket_dir,
    load_record,
    save_record,
    workspace_socket,
)
from rota.workspace import tmux as workspace_tmux
from test_terminal import SESSION, FakeTmux

TMUX = "/opt/tmux"
SOCKET = Path("/run", "rota", "tmux", "workspace.sock")
CONF = Path("/opt", "rota", "workspace.tmux.conf")
PREFIX = [TMUX, "-f", str(CONF), "-S", str(SOCKET)]


@pytest.fixture
def fake() -> FakeTmux:
    return FakeTmux()


@pytest.fixture
def record(tmp_path: Path) -> Path:
    return tmp_path / "rota" / "terminal.json"


def on_socket(
    fake: FakeTmux, record: Path, *, config_file: Path | None = CONF
) -> TmuxTerminal:
    return TmuxTerminal(
        SESSION,
        record,
        runner=fake,
        tmux=TMUX,
        socket=SOCKET,
        config_file=config_file,
    )


def opened(fake: FakeTmux, record: Path) -> TmuxTerminal:
    terminal = on_socket(fake, record)
    terminal.open_session(
        cwd=Path("/repo"), env={}, command=["claude"], window_name="main"
    )
    fake.calls.clear()
    return terminal


# record


def test_a_record_with_a_socket_round_trips(record: Path) -> None:
    value = PaneRecord(SESSION, "%0", ("%3",), socket=str(SOCKET))
    save_record(record, value)
    assert load_record(record) == value
    assert json.loads(record.read_text()) == {
        "session": SESSION,
        "main_pane": "%0",
        "created": ["%3"],
        "socket": str(SOCKET),
    }


def test_a_record_without_a_socket_has_no_socket_key(record: Path) -> None:
    save_record(record, PaneRecord(SESSION, "%0"))
    assert "socket" not in json.loads(record.read_text())
    assert load_record(record) == PaneRecord(SESSION, "%0", (), None)


@pytest.mark.parametrize("socket", [None, 3, "", "tmux/workspace.sock", ["/a"]])
def test_load_record_rejects_a_socket_that_is_not_an_absolute_path(
    record: Path, socket: object
) -> None:
    record.parent.mkdir(parents=True)
    record.write_text(
        json.dumps(
            {"session": SESSION, "main_pane": "%0", "created": [], "socket": socket}
        )
    )
    with pytest.raises(TerminalError):
        load_record(record)


# socket path and directory


def test_the_workspace_socket_is_under_rota_home_tmux(tmp_path: Path) -> None:
    assert workspace_socket(tmp_path) == tmp_path / "tmux" / "workspace.sock"


def test_ensure_socket_dir_creates_a_private_directory(tmp_path: Path) -> None:
    assert ensure_socket_dir(tmp_path) == tmp_path / "tmux" / "workspace.sock"
    mode = (tmp_path / "tmux").stat().st_mode
    assert stat.S_ISDIR(mode)
    assert stat.S_IMODE(mode) == 0o700
    assert not (tmp_path / "tmux" / "workspace.sock").exists()


def test_ensure_socket_dir_fixes_the_mode_of_an_existing_directory(
    tmp_path: Path,
) -> None:
    (tmp_path / "tmux").mkdir(mode=0o755)
    os.chmod(tmp_path / "tmux", 0o755)
    ensure_socket_dir(tmp_path)
    assert stat.S_IMODE((tmp_path / "tmux").stat().st_mode) == 0o700


def test_ensure_socket_dir_refuses_a_symlink(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (tmp_path / "tmux").symlink_to(elsewhere)
    with pytest.raises(TerminalError):
        ensure_socket_dir(tmp_path)


def test_ensure_socket_dir_refuses_a_file(tmp_path: Path) -> None:
    (tmp_path / "tmux").write_text("x")
    with pytest.raises(TerminalError):
        ensure_socket_dir(tmp_path)


# the fixed tmux configuration


def test_the_fixed_configuration_ships_in_the_terminal_package() -> None:
    import rota.terminal

    assert WORKSPACE_TMUX_CONF.parent == Path(rota.terminal.__file__).parent
    assert WORKSPACE_TMUX_CONF.name == "workspace.tmux.conf"


def test_the_fixed_configuration_matches_the_server_setup() -> None:
    lines = [
        line
        for line in WORKSPACE_TMUX_CONF.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    expected = [
        "unbind-key -a",
        *(f"unbind-key -a -T {table}" for table in workspace_tmux.SETUP_KEY_TABLES),
        *(
            f"set-option -g {name} {value}"
            for name, value in workspace_tmux.GLOBAL_OPTIONS
        ),
    ]
    assert lines == expected
    assert lines == [
        "unbind-key -a",
        "unbind-key -a -T copy-mode",
        "unbind-key -a -T copy-mode-vi",
        "unbind-key -a -T move",
        "unbind-key -a -T root",
        "set-option -g default-command /usr/bin/false",
        "set-option -g remain-on-exit on",
        "set-option -g mouse off",
    ]


# adapter argv


def test_has_session_passes_the_config_file_and_the_socket(
    fake: FakeTmux, record: Path
) -> None:
    assert on_socket(fake, record).has_session() is True
    assert fake.calls == [[*PREFIX, "has-session", "-t", f"={SESSION}"]]


def test_a_socket_without_a_config_file_passes_only_the_socket(
    fake: FakeTmux, record: Path
) -> None:
    on_socket(fake, record, config_file=None).probe_session()
    assert fake.calls == [[TMUX, "-S", str(SOCKET), "has-session", "-t", f"={SESSION}"]]


def test_open_session_names_the_window_and_records_the_socket(
    fake: FakeTmux, record: Path
) -> None:
    terminal = on_socket(fake, record)
    pane = terminal.open_session(
        cwd=Path("/repo"), env={"A": "1"}, command=["claude", "-x"], window_name="main"
    )
    assert pane == "%1"
    assert fake.calls == [
        [
            *PREFIX,
            "new-session",
            "-d",
            "-s",
            SESSION,
            "-n",
            "main",
            "-c",
            "/repo",
            "-e",
            "A=1",
            "-P",
            "-F",
            "#{pane_id}",
            "claude",
            "-x",
        ]
    ]
    assert load_record(record) == PaneRecord(SESSION, "%1", (), str(SOCKET))


def test_open_session_without_a_window_name_adds_no_name(
    fake: FakeTmux, record: Path
) -> None:
    TmuxTerminal(SESSION, record, runner=fake, tmux=TMUX).open_session(
        cwd=Path("/repo"), env={}, command=["claude"]
    )
    assert "-n" not in fake.calls[0]
    assert load_record(record) == PaneRecord(SESSION, "%1")


def test_every_call_on_a_socket_carries_the_prefix(
    fake: FakeTmux, record: Path
) -> None:
    terminal = opened(fake, record)
    fake.stdout["list-panes"] = "%1|0\n"
    split = terminal.terminal_split(["tail"])
    terminal.terminal_open_tab(["tail"], name="log")
    terminal.terminal_send(split, "hi")
    terminal.paste_main("text", buffer="b", sleep=lambda _: None)
    terminal.respawn_main(cwd=Path("/repo"), env={}, command=["claude"])
    terminal.close_pane(split)
    terminal.live_panes()
    assert fake.calls
    assert all(call[: len(PREFIX)] == PREFIX for call in fake.calls)
    assert load_record(record) == PaneRecord(SESSION, "%1", ("%3",), str(SOCKET))


def test_an_adapter_refuses_a_record_of_another_socket(
    fake: FakeTmux, record: Path
) -> None:
    opened(fake, record)
    default = TmuxTerminal(SESSION, record, runner=fake, tmux=TMUX)
    with pytest.raises(TerminalError):
        default.terminal_split(["tail"])
    assert default.main_pane_status("claude") is MainPaneStatus.NO_RECORD
    assert fake.calls == []


def test_a_socket_adapter_refuses_a_default_socket_record(
    fake: FakeTmux, record: Path
) -> None:
    save_record(record, PaneRecord(SESSION, "%1"))
    with pytest.raises(TerminalError):
        on_socket(fake, record).terminal_split(["tail"])
    assert fake.calls == []


@pytest.mark.parametrize("environ", [{}, {"TMUX": "/tmp/tmux-501/default,1,0"}])
def test_attach_on_a_socket_is_always_a_new_client(
    fake: FakeTmux, record: Path, environ: dict[str, str]
) -> None:
    assert on_socket(fake, record).attach_argv(environ) == [
        *PREFIX,
        "attach-session",
        "-t",
        f"={SESSION}",
    ]


def test_attach_on_the_default_socket_is_unchanged(
    fake: FakeTmux, record: Path
) -> None:
    terminal = TmuxTerminal(SESSION, record, runner=fake, tmux=TMUX)
    assert terminal.attach_argv({"TMUX": "x"}) == [
        TMUX,
        "switch-client",
        "-t",
        f"={SESSION}",
    ]
    assert terminal.attach_argv({}) == [TMUX, "attach-session", "-t", f"={SESSION}"]


# from_record


def test_from_record_uses_the_recorded_socket(fake: FakeTmux, record: Path) -> None:
    save_record(record, PaneRecord(SESSION, "%1", (), str(SOCKET)))
    terminal = TmuxTerminal.from_record(SESSION, record, runner=fake, tmux=TMUX)
    assert terminal.socket == SOCKET
    assert terminal.config_file is None
    assert terminal.session == SESSION
    assert terminal.record == record
    terminal.has_session()
    assert fake.calls == [[TMUX, "-S", str(SOCKET), "has-session", "-t", f"={SESSION}"]]


def test_from_record_without_a_socket_uses_the_default(
    fake: FakeTmux, record: Path
) -> None:
    save_record(record, PaneRecord(SESSION, "%1"))
    terminal = TmuxTerminal.from_record(SESSION, record, runner=fake, tmux=TMUX)
    assert terminal.socket is None
    terminal.has_session()
    assert fake.calls == [[TMUX, "has-session", "-t", f"={SESSION}"]]


def test_from_record_without_a_record_uses_the_default(record: Path) -> None:
    terminal = TmuxTerminal.from_record(SESSION, record)
    assert terminal.socket is None
    assert terminal.tmux == "tmux"


def test_from_record_with_a_malformed_record_uses_the_default(record: Path) -> None:
    record.parent.mkdir(parents=True)
    record.write_text("not json")
    assert TmuxTerminal.from_record(SESSION, record).socket is None


def test_from_record_ignores_the_socket_of_another_session(record: Path) -> None:
    save_record(record, PaneRecord("rota-other", "%1", (), str(SOCKET)))
    assert TmuxTerminal.from_record(SESSION, record).socket is None


def test_from_record_checks_the_main_pane_on_the_recorded_socket(
    fake: FakeTmux, record: Path
) -> None:
    save_record(record, PaneRecord(SESSION, "%1", (), str(SOCKET)))
    fake.stdout["list-panes"] = "%1|0|claude\n"
    terminal = TmuxTerminal.from_record(SESSION, record, runner=fake, tmux=TMUX)
    assert terminal.main_pane_status("claude") is MainPaneStatus.ALIVE
    assert all(call[:3] == [TMUX, "-S", str(SOCKET)] for call in fake.calls)
