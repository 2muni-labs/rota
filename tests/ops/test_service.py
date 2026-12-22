"""launchctl exit codes in these tests come from a measurement on macOS 15.8.1."""

import plistlib
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from rota import service
from rota.service import (
    LABELS,
    RestoreReport,
    ServiceReport,
    agent_path,
    agent_plist,
    install,
    restart_agent,
    restart_relay,
    restart_workspace,
    restore,
    run_command,
    uninstall,
)
from rota.terminal import SessionProbe

UID = 501
ROTA = Path("/home/u/.local/bin/rota")
TMUX = Path("/opt/local/bin/tmux")
UV = Path("/opt/uv/bin/uv")
HUB = Path("/home/u/hub")
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


class FakeRun:
    """Record argv. codes maps (step, label) or step to an exit code or exception."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.codes: dict[object, int | Exception] = {}
        self.plist_at_bootstrap: dict[str, bytes] = {}

    @staticmethod
    def step(argv: list[str]) -> tuple[str, str]:
        if argv[0] == service.PLUTIL:
            return "lint", Path(argv[-1]).name.removesuffix(".plist")
        if argv[0] == service.LAUNCHCTL and argv[1] == "bootout":
            return "bootout", argv[2].rsplit("/", 1)[1]
        if argv[0] == service.LAUNCHCTL and argv[1] == "bootstrap":
            return "bootstrap", Path(argv[3]).name.removesuffix(".plist")
        return argv[1], argv[2] if len(argv) > 2 else ""

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(argv)
        step, label = self.step(argv)
        if step == "bootstrap":
            self.plist_at_bootstrap[label] = Path(argv[3]).read_bytes()
        code = self.codes.get((step, label), self.codes.get(step, 0))
        if isinstance(code, Exception):
            raise code
        return subprocess.CompletedProcess(argv, code, "", "private stderr")

    def steps(self) -> list[tuple[str, str]]:
        return [self.step(argv) for argv in self.calls]


@pytest.fixture
def fake() -> FakeRun:
    return FakeRun()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home"


@pytest.fixture
def rota_home(home: Path) -> Path:
    return home / ".rota"


def agents(home: Path) -> Path:
    return home / "Library" / "LaunchAgents"


def run_install(
    fake: FakeRun, home: Path, rota_home: Path, **kwargs: object
) -> ServiceReport:
    # Every agent, the workspace server included, unless a test says otherwise.
    kwargs.setdefault("workspace", True)
    return install(
        rota=ROTA,
        tmux=TMUX,
        hub=HUB,
        home=home,
        rota_home=rota_home,
        uid=UID,
        run=fake,
        **kwargs,  # type: ignore[arg-type]
    )


# agent_path


def test_the_path_holds_rota_tmux_and_the_system_directories() -> None:
    assert (
        agent_path(rota=ROTA, tmux=TMUX)
        == f"/home/u/.local/bin:/opt/local/bin:{SYSTEM_PATH}"
    )


def test_the_path_puts_uv_after_tmux() -> None:
    assert agent_path(rota=ROTA, tmux=TMUX, uv=UV) == (
        f"/home/u/.local/bin:/opt/local/bin:/opt/uv/bin:{SYSTEM_PATH}"
    )
    assert agent_path(rota=ROTA, tmux=TMUX, uv=None) == agent_path(rota=ROTA, tmux=TMUX)


def test_a_uv_beside_tmux_is_not_repeated() -> None:
    assert agent_path(rota=ROTA, tmux=TMUX, uv=Path("/opt/local/bin/uv")) == (
        f"/home/u/.local/bin:/opt/local/bin:{SYSTEM_PATH}"
    )


NO_UV = ("rota.resume", "rota.relay", "rota.workspace")


def test_every_plist_but_resume_relay_and_workspace_carries_the_uv_directory() -> None:
    for label in LABELS:
        if label in NO_UV:
            continue
        environment = plist(label, uv=UV)["EnvironmentVariables"]
        assert environment["PATH"] == agent_path(rota=ROTA, tmux=TMUX, uv=UV)


@pytest.mark.parametrize("label", NO_UV)
def test_the_resume_relay_and_workspace_agents_never_carry_uv(label: str) -> None:
    environment = plist(label, uv=UV)["EnvironmentVariables"]
    assert environment == {
        "ROTA_HUB": str(HUB),
        "PATH": agent_path(rota=ROTA, tmux=TMUX),
    }


def test_install_writes_the_uv_directory_into_every_plist(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home, uv=UV)
    for label in LABELS:
        with (agents(home) / f"{label}.plist").open("rb") as stream:
            value = plistlib.load(stream)
        path = value["EnvironmentVariables"]["PATH"].split(":")
        assert ("/opt/uv/bin" in path) is (label not in NO_UV)


def test_the_path_keeps_the_first_of_a_repeated_directory() -> None:
    same = Path("/usr/bin/tool")
    assert agent_path(rota=same, tmux=same) == SYSTEM_PATH


def test_the_path_does_not_resolve_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real" / "rota"
    real.parent.mkdir()
    real.write_text("", encoding="utf-8")
    links = tmp_path / "links"
    links.mkdir()
    (links / "rota").symlink_to(real)
    assert agent_path(rota=links / "rota", tmux=TMUX).startswith(f"{links}:")


# agent_plist


def plist(label: str, **kwargs: object) -> dict[str, object]:
    return agent_plist(
        label,
        rota=ROTA,
        tmux=TMUX,
        hub=HUB,
        rota_home=Path("/home/u/.rota"),
        **kwargs,  # type: ignore[arg-type]
    )


def test_the_labels_match_the_design() -> None:
    assert LABELS == (
        "rota.session",
        "rota.doctor",
        "rota.gc",
        "rota.track",
        "rota.fulltest",
        "rota.upgrade",
        "rota.resume",
        "rota.daily",
        "rota.relay",
        "rota.workspace",
    )
    assert service.RELAY_LABEL == "rota.relay"
    assert service.WORKSPACE_LABEL == "rota.workspace"


@pytest.mark.parametrize(
    ("label", "arguments"),
    [
        ("rota.session", ["service", "restore"]),
        ("rota.doctor", ["doctor"]),
        ("rota.gc", ["gc"]),
        ("rota.track", ["track", "sync", "--all"]),
        ("rota.fulltest", ["fulltest", "--all"]),
        ("rota.upgrade", ["upgrade", "--auto"]),
        ("rota.resume", ["upgrade", "--resume-only"]),
        ("rota.daily", ["daily"]),
        ("rota.relay", ["relay", "serve"]),
        ("rota.workspace", ["workspace", "serve"]),
    ],
)
def test_each_agent_runs_the_absolute_rota(label: str, arguments: list[str]) -> None:
    value = plist(label)
    assert value["Label"] == label
    assert value["ProgramArguments"] == [str(ROTA), *arguments]


def test_each_agent_logs_to_its_own_file() -> None:
    for label in LABELS:
        value = plist(label)
        log = f"/home/u/.rota/service/{label}.log"
        assert value["StandardOutPath"] == log
        assert value["StandardErrorPath"] == log


def test_the_environment_holds_only_the_hub_and_path() -> None:
    for label in LABELS:
        assert plist(label)["EnvironmentVariables"] == {
            "ROTA_HUB": str(HUB),
            "PATH": agent_path(rota=ROTA, tmux=TMUX),
        }


def test_a_custom_rota_home_is_passed_on() -> None:
    environment = plist("rota.gc", custom_rota_home=True)["EnvironmentVariables"]
    assert environment == {
        "ROTA_HUB": str(HUB),
        "ROTA_HOME": "/home/u/.rota",
        "PATH": agent_path(rota=ROTA, tmux=TMUX),
    }


def schedule_keys(value: dict[str, object]) -> dict[str, object]:
    common = {
        "Label",
        "ProgramArguments",
        "EnvironmentVariables",
        "StandardOutPath",
        "StandardErrorPath",
    }
    return {key: item for key, item in value.items() if key not in common}


def test_the_session_agent_runs_at_load_and_leaves_its_processes() -> None:
    assert schedule_keys(plist("rota.session")) == {
        "RunAtLoad": True,
        "AbandonProcessGroup": True,
    }


def test_the_doctor_agent_runs_every_ten_minutes_and_not_at_load() -> None:
    assert schedule_keys(plist("rota.doctor")) == {"StartInterval": 600}


def test_the_gc_agent_runs_once_a_day_and_not_at_load() -> None:
    assert schedule_keys(plist("rota.gc")) == {
        "StartCalendarInterval": {"Hour": 4, "Minute": 0}
    }


def test_the_track_agent_runs_every_ten_minutes_and_not_at_load() -> None:
    assert schedule_keys(plist("rota.track")) == {"StartInterval": 600}


def test_the_upgrade_agent_runs_every_ten_minutes_and_not_at_load() -> None:
    assert schedule_keys(plist("rota.upgrade")) == {"StartInterval": 600}


def test_the_resume_agent_runs_every_minute_and_not_at_load() -> None:
    assert schedule_keys(plist("rota.resume")) == {"StartInterval": 60}


def test_the_fulltest_agent_runs_once_a_day_and_not_at_load() -> None:
    assert schedule_keys(plist("rota.fulltest")) == {
        "StartCalendarInterval": {"Hour": 3, "Minute": 0}
    }


def test_the_workspace_agent_runs_at_load_and_again_after_a_failure() -> None:
    # Measured on macOS 15.8.3: with SuccessfulExit false, launchd starts a new
    # process about 10 s after a signal or a non-zero exit, and none after 0.
    assert schedule_keys(plist("rota.workspace")) == {
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
    }


def test_the_relay_agent_runs_at_load_and_again_after_a_failure() -> None:
    # Measured on macOS 15.8.3: a program that ends with 143 after
    # launchctl kill TERM is started again about 11 s later; one that ends with 0
    # is not. rota relay serve ends with 128 + the signal for that reason.
    assert schedule_keys(plist("rota.relay")) == {
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
    }


def test_the_relay_agent_passes_a_custom_rota_home() -> None:
    environment = plist("rota.relay", custom_rota_home=True, uv=UV)[
        "EnvironmentVariables"
    ]
    assert environment == {
        "ROTA_HUB": str(HUB),
        "PATH": agent_path(rota=ROTA, tmux=TMUX),
        "ROTA_HOME": "/home/u/.rota",
    }
    value = plist("rota.relay")
    assert value["StandardOutPath"] == "/home/u/.rota/service/rota.relay.log"
    assert value["StandardErrorPath"] == "/home/u/.rota/service/rota.relay.log"


def test_the_workspace_agent_passes_a_custom_rota_home() -> None:
    environment = plist("rota.workspace", custom_rota_home=True, uv=UV)[
        "EnvironmentVariables"
    ]
    assert environment == {
        "ROTA_HUB": str(HUB),
        "ROTA_HOME": "/home/u/.rota",
        "PATH": agent_path(rota=ROTA, tmux=TMUX),
    }


def test_the_fulltest_agent_has_no_session_target() -> None:
    environment = plist("rota.fulltest")["EnvironmentVariables"]
    assert "ROTA_TARGET" not in environment  # type: ignore[operator]


def test_the_track_agent_has_no_session_target() -> None:
    environment = plist("rota.track")["EnvironmentVariables"]
    assert "ROTA_TARGET" not in environment  # type: ignore[operator]


def test_an_unknown_label_is_refused() -> None:
    with pytest.raises(ValueError):
        plist("rota.other")


# install


def test_install_loads_every_agent_in_order(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    report = run_install(fake, home, rota_home)
    assert report == ServiceReport(ok=True, done=LABELS)
    assert fake.steps() == [
        (step, label) for label in LABELS for step in ("bootout", "lint", "bootstrap")
    ]


def test_install_uses_the_measured_commands(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home)
    path = agents(home) / "rota.session.plist"
    assert fake.calls[:3] == [
        ["/bin/launchctl", "bootout", f"gui/{UID}/rota.session"],
        ["/usr/bin/plutil", "-lint", str(path)],
        ["/bin/launchctl", "bootstrap", f"gui/{UID}", str(path)],
    ]


def test_install_never_uses_kickstart_or_asuser(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home)
    flat = {word for argv in fake.calls for word in argv}
    assert "kickstart" not in flat
    assert "asuser" not in flat


def test_install_creates_the_missing_directories(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    assert not home.exists()
    run_install(fake, home, rota_home)
    assert agents(home).is_dir()
    assert (rota_home / "service").is_dir()


def test_install_writes_the_plist_before_bootstrap(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home)
    for label in LABELS:
        expected = agent_plist(
            label, rota=ROTA, tmux=TMUX, hub=HUB, rota_home=rota_home
        )
        assert plistlib.loads(fake.plist_at_bootstrap[label]) == expected
        assert (
            plistlib.loads((agents(home) / f"{label}.plist").read_bytes()) == expected
        )


def test_install_leaves_no_temporary_file(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home)
    assert sorted(path.name for path in agents(home).iterdir()) == sorted(
        f"{label}.plist" for label in LABELS
    )


def test_install_passes_a_custom_rota_home(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home, custom_rota_home=True)
    value = plistlib.loads((agents(home) / "rota.gc.plist").read_bytes())
    assert value["EnvironmentVariables"]["ROTA_HOME"] == str(rota_home)


def test_a_label_that_is_not_loaded_is_not_a_failure(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    fake.codes["bootout"] = 3  # measured: No such process
    assert run_install(fake, home, rota_home).ok is True


def test_installing_again_unloads_first_and_replaces_the_plist(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home)
    fake.calls.clear()
    assert run_install(fake, home, rota_home).ok is True
    assert fake.steps()[0] == ("bootout", "rota.session")


def test_an_unexpected_bootout_failure_stops_before_writing(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    fake.codes[("bootout", "rota.doctor")] = 5
    report = run_install(fake, home, rota_home)
    assert report == ServiceReport(
        ok=False, done=("rota.session",), failed=("rota.doctor bootout exit=5",)
    )
    assert not (agents(home) / "rota.doctor.plist").exists()
    assert fake.steps()[-1] == ("bootout", "rota.doctor")


def test_a_failed_lint_removes_the_plist_and_skips_bootstrap(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    fake.codes[("lint", "rota.session")] = 1
    report = run_install(fake, home, rota_home)
    assert report == ServiceReport(ok=False, failed=("rota.session lint exit=1",))
    assert not (agents(home) / "rota.session.plist").exists()
    assert ("bootstrap", "rota.session") not in fake.steps()


def test_a_failed_bootstrap_stops_the_install(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    fake.codes[("bootstrap", "rota.doctor")] = 5
    report = run_install(fake, home, rota_home)
    assert report == ServiceReport(
        ok=False, done=("rota.session",), failed=("rota.doctor bootstrap exit=5",)
    )
    assert ("bootout", "rota.gc") not in fake.steps()


@pytest.mark.parametrize(
    ("step", "error", "name"),
    [
        ("bootout", OSError("private"), "OSError"),
        ("lint", subprocess.TimeoutExpired("x", 30), "TimeoutExpired"),
        ("bootstrap", OSError("private"), "OSError"),
    ],
)
def test_a_command_that_cannot_run_is_reported_by_its_exception_name(
    fake: FakeRun,
    home: Path,
    rota_home: Path,
    step: str,
    error: Exception,
    name: str,
) -> None:
    fake.codes[step] = error
    report = run_install(fake, home, rota_home)
    assert report == ServiceReport(ok=False, failed=(f"rota.session {step} {name}",))


def test_the_report_holds_no_command_output(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    fake.codes["bootstrap"] = 5
    assert "private" not in str(run_install(fake, home, rota_home))


# install without the workspace server: neither the relay nor the server


SKIPPED = ("rota.relay", "rota.workspace")
WITHOUT = tuple(label for label in LABELS if label not in SKIPPED)


@pytest.mark.parametrize("kwargs", [{"workspace": False}, {}])
def test_install_skips_the_workspace_agent_without_its_config(
    fake: FakeRun, home: Path, rota_home: Path, kwargs: dict[str, object]
) -> None:
    # {} leaves workspace at the default, which is False.
    report = install(
        rota=ROTA,
        tmux=TMUX,
        hub=HUB,
        home=home,
        rota_home=rota_home,
        uid=UID,
        run=fake,
        **kwargs,  # type: ignore[arg-type]
    )
    assert report == ServiceReport(ok=True, done=WITHOUT, skipped=SKIPPED)
    assert fake.steps() == [
        *(
            (step, label)
            for label in WITHOUT
            for step in ("bootout", "lint", "bootstrap")
        ),
        ("bootout", "rota.relay"),
        ("bootout", "rota.workspace"),
    ]
    assert fake.calls[-2] == [
        "/bin/launchctl",
        "bootout",
        f"gui/{UID}/rota.relay",
    ]
    assert fake.calls[-1] == [
        "/bin/launchctl",
        "bootout",
        f"gui/{UID}/rota.workspace",
    ]
    assert sorted(path.name for path in agents(home).iterdir()) == sorted(
        f"{label}.plist" for label in WITHOUT
    )


def test_install_without_the_config_removes_an_earlier_workspace_agent(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home)
    assert (agents(home) / "rota.workspace.plist").exists()
    assert (agents(home) / "rota.relay.plist").exists()
    other = agents(home) / "other.plist"
    other.write_bytes(b"other")
    fake.calls.clear()
    report = run_install(fake, home, rota_home, workspace=False)
    assert report.skipped == SKIPPED
    assert "rota.workspace" not in report.done
    assert "rota.relay" not in report.done
    assert not (agents(home) / "rota.workspace.plist").exists()
    assert not (agents(home) / "rota.relay.plist").exists()
    assert other.read_bytes() == b"other"
    assert fake.steps()[-1] == ("bootout", "rota.workspace")


def test_a_workspace_agent_that_is_not_loaded_is_still_skipped(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    fake.codes[("bootout", "rota.relay")] = 3
    fake.codes[("bootout", "rota.workspace")] = 3
    report = run_install(fake, home, rota_home, workspace=False)
    assert report == ServiceReport(ok=True, done=WITHOUT, skipped=SKIPPED)


@pytest.mark.parametrize(
    ("code", "reason"), [(5, "exit=5"), (OSError("private"), "OSError")]
)
def test_a_failed_workspace_bootout_stops_and_keeps_its_plist(
    fake: FakeRun, home: Path, rota_home: Path, code: int | Exception, reason: str
) -> None:
    run_install(fake, home, rota_home)
    fake.calls.clear()
    fake.codes[("bootout", "rota.workspace")] = code
    report = run_install(fake, home, rota_home, workspace=False)
    assert report == ServiceReport(
        ok=False,
        done=WITHOUT,
        skipped=("rota.relay",),
        failed=(f"rota.workspace bootout {reason}",),
    )
    assert (agents(home) / "rota.workspace.plist").exists()


@pytest.mark.parametrize(
    ("code", "reason"), [(5, "exit=5"), (OSError("private"), "OSError")]
)
def test_a_failed_relay_bootout_stops_and_keeps_its_plist(
    fake: FakeRun, home: Path, rota_home: Path, code: int | Exception, reason: str
) -> None:
    run_install(fake, home, rota_home)
    fake.calls.clear()
    fake.codes[("bootout", "rota.relay")] = code
    report = run_install(fake, home, rota_home, workspace=False)
    assert report == ServiceReport(
        ok=False,
        done=WITHOUT,
        failed=(f"rota.relay bootout {reason}",),
    )
    assert (agents(home) / "rota.relay.plist").exists()
    assert (agents(home) / "rota.workspace.plist").exists()
    assert fake.steps()[-1] == ("bootout", "rota.relay")


def test_install_with_the_config_loads_the_workspace_agent_last(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    report = run_install(fake, home, rota_home, workspace=True)
    assert report == ServiceReport(ok=True, done=LABELS)
    assert fake.steps()[-6:] == [
        ("bootout", "rota.relay"),
        ("lint", "rota.relay"),
        ("bootstrap", "rota.relay"),
        ("bootout", "rota.workspace"),
        ("lint", "rota.workspace"),
        ("bootstrap", "rota.workspace"),
    ]
    value = plistlib.loads(fake.plist_at_bootstrap["rota.workspace"])
    assert value == agent_plist(
        "rota.workspace", rota=ROTA, tmux=TMUX, hub=HUB, rota_home=rota_home
    )
    value = plistlib.loads(fake.plist_at_bootstrap["rota.relay"])
    assert value == agent_plist(
        "rota.relay", rota=ROTA, tmux=TMUX, hub=HUB, rota_home=rota_home
    )


# restart_workspace


def test_restart_workspace_sends_term_to_the_agent(fake: FakeRun) -> None:
    assert restart_workspace(uid=UID, run=fake) == "restarted"
    assert fake.calls == [
        ["/bin/launchctl", "kill", "TERM", f"gui/{UID}/rota.workspace"]
    ]


@pytest.mark.parametrize(
    ("code", "result"),
    [
        (0, "restarted"),
        (113, "not_loaded"),
        (3, "failed"),
        (1, "failed"),
        (OSError("private"), "failed"),
        (subprocess.TimeoutExpired(["launchctl"], 30), "failed"),
    ],
)
def test_restart_workspace_reads_the_measured_exit_codes(
    fake: FakeRun, code: int | Exception, result: str
) -> None:
    fake.codes["kill"] = code
    assert restart_workspace(uid=UID, run=fake) == result
    assert len(fake.calls) == 1


def test_restart_workspace_never_uses_kickstart(fake: FakeRun) -> None:
    for code in (0, 113, 5):
        fake.codes["kill"] = code
        restart_workspace(uid=UID, run=fake)
    assert all(argv[1] == "kill" for argv in fake.calls)


# restart_relay


def test_relay_kill_argv_names_the_relay_agent() -> None:
    assert service.relay_kill_argv(UID) == [
        "/bin/launchctl",
        "kill",
        "TERM",
        f"gui/{UID}/rota.relay",
    ]


def test_restart_relay_sends_term_to_the_agent(fake: FakeRun) -> None:
    assert restart_relay(uid=UID, run=fake) == "restarted"
    assert fake.calls == [["/bin/launchctl", "kill", "TERM", f"gui/{UID}/rota.relay"]]


@pytest.mark.parametrize(
    ("code", "result"),
    [
        (0, "restarted"),
        (113, "not_loaded"),
        (3, "failed"),
        (1, "failed"),
        (OSError("private"), "failed"),
        (subprocess.TimeoutExpired(["launchctl"], 30), "failed"),
    ],
)
def test_restart_relay_reads_the_measured_exit_codes(
    fake: FakeRun, code: int | Exception, result: str
) -> None:
    fake.codes["kill"] = code
    assert restart_relay(uid=UID, run=fake) == result
    assert len(fake.calls) == 1


def test_restart_relay_never_uses_kickstart(fake: FakeRun) -> None:
    for code in (0, 113, 5):
        fake.codes["kill"] = code
        restart_relay(uid=UID, run=fake)
    assert all(argv[1] == "kill" for argv in fake.calls)


# restart_agent (m-relay-restart-dedupe)

AGENT_KILL = ["/bin/launchctl", "kill", "TERM", f"gui/{UID}/rota.relay"]


class KwRun:
    """Record argv and keyword arguments; answer with code or raise it."""

    def __init__(self, code: int | Exception = 0) -> None:
        self.code = code
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(
        self, argv: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kwargs))
        if isinstance(self.code, Exception):
            raise self.code
        return subprocess.CompletedProcess(argv, self.code, "", "private stderr")


@pytest.mark.parametrize(
    ("code", "result"),
    [
        (0, "restarted"),
        (113, "not_loaded"),
        (3, "failed"),
        (1, "failed"),
        (OSError("private"), "failed"),
        (subprocess.TimeoutExpired(["launchctl"], 30), "failed"),
        (subprocess.CalledProcessError(1, ["launchctl"]), "failed"),
    ],
)
def test_restart_agent_reads_the_measured_exit_codes(
    code: int | Exception, result: str
) -> None:
    run = KwRun(code)
    assert restart_agent(AGENT_KILL, run=run) == result
    assert run.calls == [(AGENT_KILL, {})]


def test_restart_agent_passes_a_timeout_only_when_given() -> None:
    run = KwRun()
    assert restart_agent(AGENT_KILL, run=run, timeout=30) == "restarted"
    assert restart_agent(AGENT_KILL, run=run) == "restarted"
    assert run.calls == [(AGENT_KILL, {"timeout": 30}), (AGENT_KILL, {})]


def test_restart_agent_never_raises_another_error_type() -> None:
    run = KwRun(ValueError("not a process error"))
    with pytest.raises(ValueError):
        restart_agent(AGENT_KILL, run=run)


@pytest.mark.parametrize(
    ("restart", "argv"),
    [
        (restart_workspace, service.workspace_kill_argv(UID)),
        (restart_relay, service.relay_kill_argv(UID)),
    ],
)
def test_the_named_restarts_delegate_to_restart_agent(
    monkeypatch: pytest.MonkeyPatch, restart, argv: list[str]
) -> None:
    seen: list[tuple[list[str], object, object]] = []

    def spy(argv: Sequence[str], *, run: object = None, timeout: object = None) -> str:
        seen.append((list(argv), run, timeout))
        return "not_loaded"

    monkeypatch.setattr(service, "restart_agent", spy)
    run = KwRun()
    assert restart(uid=UID, run=run) == "not_loaded"
    assert seen == [(argv, run, None)]
    assert run.calls == []


# uninstall


def test_uninstall_unloads_and_removes_every_agent(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home)
    fake.calls.clear()
    assert uninstall(home=home, uid=UID, run=fake) == ServiceReport(
        ok=True, done=LABELS
    )
    assert fake.calls == [
        ["/bin/launchctl", "bootout", f"gui/{UID}/{label}"] for label in LABELS
    ]
    assert list(agents(home).iterdir()) == []


def test_uninstall_of_nothing_is_fine(fake: FakeRun, home: Path) -> None:
    fake.codes["bootout"] = 3  # measured: not loaded
    report = uninstall(home=home, uid=UID, run=fake)
    assert report == ServiceReport(ok=True, done=LABELS)


def test_uninstall_keeps_a_plist_it_could_not_unload_and_continues(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home)
    fake.codes[("bootout", "rota.session")] = 5
    report = uninstall(home=home, uid=UID, run=fake)
    assert report == ServiceReport(
        ok=False,
        done=(
            "rota.doctor",
            "rota.gc",
            "rota.track",
            "rota.fulltest",
            "rota.upgrade",
            "rota.resume",
            "rota.daily",
            "rota.relay",
            "rota.workspace",
        ),
        failed=("rota.session bootout exit=5",),
    )
    assert (agents(home) / "rota.session.plist").exists()
    assert not (agents(home) / "rota.gc.plist").exists()


def test_uninstall_leaves_other_files(
    fake: FakeRun, home: Path, rota_home: Path
) -> None:
    run_install(fake, home, rota_home)
    other = agents(home) / "com.example.other.plist"
    other.write_text("x", encoding="utf-8")
    log = rota_home / "service" / "rota.gc.log"
    log.write_text("x", encoding="utf-8")
    uninstall(home=home, uid=UID, run=fake)
    assert other.exists()
    assert log.exists()


def test_uninstall_reports_a_command_that_cannot_run(fake: FakeRun, home: Path) -> None:
    fake.codes[("bootout", "rota.gc")] = OSError("private")
    report = uninstall(home=home, uid=UID, run=fake)
    assert report.failed == ("rota.gc bootout OSError",)
    assert report.ok is False


# restore


class FakeTerminal:
    def __init__(self, probes: dict[str, SessionProbe | Exception]) -> None:
        self.probes = probes
        self.seen: list[tuple[str, Path]] = []

    def __call__(self, session: str, record: Path) -> FakeTerminal:
        self.seen.append((session, record))
        self.current = session
        return self

    def probe_session(self) -> SessionProbe:
        value = self.probes[self.current]
        if isinstance(value, Exception):
            raise value
        return value


def record_for(rota_home: Path, *names: str) -> None:
    for name in names:
        path = rota_home / name / "terminal.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")


def run_restore(
    fake: FakeRun,
    rota_home: Path,
    probes: dict[str, SessionProbe | Exception],
    targets: Sequence[str],
) -> tuple[RestoreReport, FakeTerminal]:
    terminal = FakeTerminal(probes)
    report = restore(
        targets,
        rota=ROTA,
        rota_home=rota_home,
        run=fake,
        terminal=terminal,  # type: ignore[arg-type]
    )
    return report, terminal


def test_restore_opens_only_a_target_whose_session_is_absent(
    fake: FakeRun, rota_home: Path
) -> None:
    record_for(rota_home, "one")
    report, terminal = run_restore(
        fake, rota_home, {"rota-one": SessionProbe.ABSENT}, ["one"]
    )
    assert report == RestoreReport(opened=("one",))
    assert fake.calls == [[str(ROTA), "open", "one", "--no-attach"]]
    assert terminal.seen == [("rota-one", rota_home / "one" / "terminal.json")]


def test_restore_never_opens_when_the_session_exists(
    fake: FakeRun, rota_home: Path
) -> None:
    record_for(rota_home, "one")
    report, _ = run_restore(
        fake, rota_home, {"rota-one": SessionProbe.PRESENT}, ["one"]
    )
    assert report == RestoreReport(already_open=("one",))
    assert fake.calls == []


def test_restore_never_opens_when_tmux_cannot_be_asked(
    fake: FakeRun, rota_home: Path
) -> None:
    """A failed tmux run must not look like a missing session (measured: exit 127)."""
    record_for(rota_home, "one")
    report, _ = run_restore(
        fake, rota_home, {"rota-one": SessionProbe.UNAVAILABLE}, ["one"]
    )
    assert report == RestoreReport(failed=("one unavailable",))
    assert fake.calls == []


def test_restore_skips_a_target_without_a_record(
    fake: FakeRun, rota_home: Path
) -> None:
    report, terminal = run_restore(fake, rota_home, {}, ["one"])
    assert report == RestoreReport()
    assert fake.calls == []
    assert terminal.seen == []


def test_restore_handles_targets_in_name_order_and_continues_after_a_failure(
    fake: FakeRun, rota_home: Path
) -> None:
    record_for(rota_home, "a", "b", "c", "d")
    fake.codes[("open", "a")] = 70
    fake.codes[("open", "b")] = OSError("private")
    report, _ = run_restore(
        fake,
        rota_home,
        {
            "rota-a": SessionProbe.ABSENT,
            "rota-b": SessionProbe.ABSENT,
            "rota-c": SessionProbe.PRESENT,
            "rota-d": SessionProbe.ABSENT,
        },
        ["d", "c", "b", "a"],
    )
    assert report == RestoreReport(
        opened=("d",),
        already_open=("c",),
        failed=("a open exit=70", "b open OSError"),
    )


# run_command


def test_run_command_uses_an_argument_list_and_a_time_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def fake_run(argv: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["argv"] = argv
        seen.update(kwargs)
        return subprocess.CompletedProcess(["x"], 0, "", "")

    monkeypatch.setattr(service.subprocess, "run", fake_run)
    run_command(("/bin/launchctl", "print"))
    assert seen["argv"] == ["/bin/launchctl", "print"]
    assert seen.get("shell", False) is False
    assert seen["capture_output"] is True
    assert seen["text"] is True
    assert seen["check"] is False
    assert seen["timeout"] == 30


# rota.daily (m-daily-launchd)


def test_the_daily_agent_runs_at_eight_fifty_seven_and_not_at_load() -> None:
    assert schedule_keys(plist("rota.daily")) == {
        "StartCalendarInterval": {"Hour": 8, "Minute": 57}
    }


def test_the_daily_agent_has_no_session_target() -> None:
    environment = plist("rota.daily", uv=UV)["EnvironmentVariables"]
    assert "ROTA_TARGET" not in environment  # type: ignore[operator]
    assert environment["ROTA_HUB"] == str(HUB)  # type: ignore[index]
