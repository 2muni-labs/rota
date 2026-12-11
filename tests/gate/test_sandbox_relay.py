"""The contract relay's sandbox profile and its parameters (m-relay-profile).

The real sandbox-exec checks of the profile are in test_sandbox_real.py.
"""

import dataclasses
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import rota
from rota import sandbox
from rota.sandbox import RelaySandbox, SandboxError

BOX = RelaySandbox(
    python_exe=Path("/py/bin/python"),
    python_real=Path("/py/real/python3.14"),
    python_env=Path("/py"),
    python_base=Path("/py/base"),
    package=Path("/py/lib/site-packages"),
    hub=Path("/src/rota"),
    repos=(Path("/src/rota"), Path("/src/app")),
    runtime_dirs=(Path("/home/u/.rota/rota"), Path("/home/u/.rota/app")),
    state_db=Path("/home/u/.rota/state.db"),
    version_files=(
        Path("/home/u/.rota/agents.json"),
        Path("/home/u/.rota/latest.json"),
    ),
    relay_dir=Path("/home/u/.rota/relay"),
    config_file=Path("/home/u/.rota/config"),
    secrets_dir=Path("/home/u/.rota/secrets"),
    clt=Path("/Library/Developer/CommandLineTools"),
    claude=Path("/home/u/.local/bin/claude"),
    claude_real=Path("/home/u/.local/share/claude/versions/2.1.337"),
    tmux=Path("/opt/local/bin/tmux"),
    tmux_real=Path("/opt/local/bin/tmux"),
    tmux_prefix=Path("/opt/local"),
)
BARE = dataclasses.replace(
    BOX,
    repos=(Path("/src/rota"),),
    runtime_dirs=(Path("/home/u/.rota/rota"),),
    version_files=(),
    clt=None,
    claude=None,
    claude_real=None,
    tmux=None,
    tmux_real=None,
    tmux_prefix=None,
)


def used(profile: str) -> set[str]:
    return set(re.findall(r'\(param "([A-Z0-9_]+)"\)', profile))


def defined(wrapped: list[str]) -> list[str]:
    return [
        wrapped[i + 1].split("=", 1)[0]
        for i, word in enumerate(wrapped)
        if word == "-D"
    ]


# --- the profile text ------------------------------------------------------------


@pytest.mark.parametrize("box", [BOX, BARE], ids=["full", "bare"])
def test_the_profile_denies_by_default(box: RelaySandbox) -> None:
    profile = sandbox.relay_profile(box)
    assert profile.startswith('(version 1)\n(deny default)\n(import "system.sb")\n')
    assert "(allow default)" not in profile


@pytest.mark.parametrize("box", [BOX, BARE], ids=["full", "bare"])
def test_every_parameter_is_both_used_and_defined(box: RelaySandbox) -> None:
    profile = sandbox.relay_profile(box)
    wrapped = sandbox.wrap_relay([], box, executable="/x")
    assert wrapped[1:3] == ["-p", profile]
    names = defined(wrapped)
    assert len(names) == len(set(names))
    assert used(profile) == set(names)


def test_the_bare_profile_has_no_optional_parameters() -> None:
    names = used(sandbox.relay_profile(BARE))
    for name in ("CLT", "CLAUDE", "CLAUDE_REAL", "TMUX", "TMUX_REAL", "TMUX_PREFIX"):
        assert name not in names
    assert "VERSION_0" not in names and "REPO_1" not in names


def test_the_profile_never_names_a_path() -> None:
    profile = sandbox.relay_profile(BOX)
    for word in ("/home", "/Users", ".rota", "/src", "/opt", "/Library", "HOME"):
        assert word not in profile


def test_the_profile_ends_with_the_config_and_secrets_deny() -> None:
    profile = sandbox.relay_profile(BOX).rstrip()
    tail = profile[profile.rindex("(deny ") :]
    assert tail.startswith("(deny file-read* file-read-metadata file-write*")
    assert used(tail) == {"CONFIG", "SECRETS"}
    assert '(literal (param "CONFIG"))' in tail
    assert '(subpath (param "SECRETS"))' in tail
    assert profile.count("(deny ") == 2  # (deny default) and this one


def test_the_profile_opens_only_the_relay_socket() -> None:
    lines = [
        line.strip()
        for line in sandbox.relay_profile(BOX).splitlines()
        if "network" in line
    ]
    assert lines == [
        "(allow network-bind (local unix-socket (path-literal"
        ' (string-append (param "RELAY_DIR") "/relay.sock"))))'
    ]
    assert "(allow system-socket)" in sandbox.relay_profile(BOX)


def test_the_profile_writes_only_the_relay_directory() -> None:
    # Writing state.db-wal is writing the database: a forged frame reaches
    # state.db at the next checkpoint. The supervisor's holder keeps the
    # sidecars in place instead (h-docs-relay-4).
    profile = sandbox.relay_profile(BOX)
    blocks = re.findall(r"\(allow [^()]*file-write\*[^\n]*(?:\n  [^\n]*)*", profile)
    text = "\n".join(blocks)
    assert used(text) == {"RELAY_DIR"}
    assert '(subpath (param "RELAY_DIR"))' in text
    assert re.findall(r'"(/[^"]+)"', text) == ["/dev/null"]


FRAMEWORK_APP = "/Resources/Python.app/Contents/MacOS/Python"


def test_the_profile_runs_only_the_named_programs() -> None:
    profile = sandbox.relay_profile(BOX)
    execs = re.findall(r"\(allow process-exec[^\n]*(?:\n  [^\n]*)*", profile)
    text = "\n".join(execs)
    assert used(text) == {
        "PYTHON_EXE",
        "PYTHON_REAL",
        "PYTHON_BASE",
        "CLT",
        "CLAUDE",
        "CLAUDE_REAL",
        "TMUX",
        "TMUX_REAL",
    }
    # "/usr/bin/git" here is only the suffix of the developer directory's git.
    assert set(re.findall(r'"(/[^"]+)"', text)) == {
        "/usr/bin/git",
        "/usr/bin/sw_vers",
        FRAMEWORK_APP,
    }
    # A framework build's bin/python3.14 runs Python.app again (ci-macos, 12-09).
    assert execs[0].startswith(
        "(allow process-exec\n"
        '  (literal (param "PYTHON_EXE"))\n'
        '  (literal (param "PYTHON_REAL"))\n'
        f'  (literal (string-append (param "PYTHON_BASE") "{FRAMEWORK_APP}"))\n'
    )
    assert '(string-append (param "CLT") "/usr/bin/git")' in text
    # git runs from the developer directory, never through the xcrun shim
    # /usr/bin/git, which runs xcodebuild when full Xcode is selected (#972).
    assert '(literal "/usr/bin/git")' not in profile
    assert "/bin/sh" not in profile
    assert "with no-sandbox" not in profile


def test_the_profile_reads_only_the_git_directory_of_each_repository() -> None:
    profile = sandbox.relay_profile(BOX)
    for name in ("HUB", "REPO_0", "REPO_1"):
        assert f'(literal (param "{name}"))' in profile
        assert f'(subpath (string-append (param "{name}") "/.git"))' in profile
        assert f'(subpath (param "{name}"))' not in profile
    assert '(literal (string-append (param "HUB") "/targets.toml"))' in profile
    assert '(literal (string-append (param "HUB") "/config/pins.toml"))' in profile


def test_the_profile_reads_only_three_runtime_subdirectories() -> None:
    profile = sandbox.relay_profile(BOX)
    for name in ("RUNTIME_0", "RUNTIME_1"):
        found = re.findall(
            rf'\(subpath \(string-append \(param "{name}"\) "(/[a-z]+)"\)\)', profile
        )
        assert sorted(found) == ["/results", "/reviews", "/tasks"]
        assert f'(subpath (param "{name}"))' not in profile
        assert f'(literal (param "{name}"))' not in profile


# --- wrap_relay ------------------------------------------------------------------


def test_wrap_relay_passes_every_parameter_in_order() -> None:
    argv = ["/py/bin/python", "-I", "-m", "rota.cli", "relay", "run"]
    wrapped = sandbox.wrap_relay(argv, BOX, executable="/usr/bin/sandbox-exec")
    params = [
        "PYTHON_EXE=/py/bin/python",
        "PYTHON_REAL=/py/real/python3.14",
        "PYTHON_ENV=/py",
        "PYTHON_BASE=/py/base",
        "PACKAGE=/py/lib/site-packages",
        "HUB=/src/rota",
        "STATE_DB=/home/u/.rota/state.db",
        "RELAY_DIR=/home/u/.rota/relay",
        "CONFIG=/home/u/.rota/config",
        "SECRETS=/home/u/.rota/secrets",
        "REPO_0=/src/rota",
        "REPO_1=/src/app",
        "RUNTIME_0=/home/u/.rota/rota",
        "RUNTIME_1=/home/u/.rota/app",
        "VERSION_0=/home/u/.rota/agents.json",
        "VERSION_1=/home/u/.rota/latest.json",
        "CLT=/Library/Developer/CommandLineTools",
        "CLAUDE=/home/u/.local/bin/claude",
        "CLAUDE_REAL=/home/u/.local/share/claude/versions/2.1.337",
        "TMUX=/opt/local/bin/tmux",
        "TMUX_REAL=/opt/local/bin/tmux",
        "TMUX_PREFIX=/opt/local",
    ]
    expected = ["/usr/bin/sandbox-exec", "-p", sandbox.relay_profile(BOX)]
    for param in params:
        expected += ["-D", param]
    assert wrapped == [*expected, *argv]


def test_wrap_relay_without_optional_parts() -> None:
    wrapped = sandbox.wrap_relay(["/py/bin/python"], BARE, executable="/x")
    assert defined(wrapped) == [
        "PYTHON_EXE",
        "PYTHON_REAL",
        "PYTHON_ENV",
        "PYTHON_BASE",
        "PACKAGE",
        "HUB",
        "STATE_DB",
        "RELAY_DIR",
        "CONFIG",
        "SECRETS",
        "REPO_0",
        "RUNTIME_0",
    ]
    assert wrapped[-1] == "/py/bin/python"


def test_wrap_relay_does_not_resolve_paths(tmp_path: Path) -> None:
    link = tmp_path / "python"
    link.symlink_to(sys.executable)
    wrapped = sandbox.wrap_relay(
        [], dataclasses.replace(BOX, python_exe=link), executable="/x"
    )
    assert f"PYTHON_EXE={link}" in wrapped


@pytest.mark.parametrize(
    "change",
    [
        {"hub": Path("src/rota")},
        {"state_db": Path("state.db")},
        {"repos": (Path("/src/rota"), Path("app"))},
        {"runtime_dirs": (Path("rota"),)},
        {"version_files": (Path("agents.json"),)},
        {"clt": Path("CommandLineTools")},
        {"relay_dir": "/home/u/.rota/relay"},
        {"hub": Path('/src/ro"ta')},
        {"config_file": Path("/home/u/.rota/con\\fig")},
        {"secrets_dir": Path("/home/u/.rota/sec\nrets")},
        {"repos": ()},
        {"runtime_dirs": ()},
        {"claude_real": None},
        {"claude": None},
        {"tmux_prefix": None},
        {"tmux": None, "tmux_real": None},
    ],
)
def test_wrap_relay_refuses_a_bad_box(change: dict[str, object]) -> None:
    box = dataclasses.replace(BOX, **change)  # type: ignore[arg-type]
    with pytest.raises(SandboxError) as caught:
        sandbox.wrap_relay(["/py/bin/python"], box, executable="/x")
    assert re.search("[가-힣]", str(caught.value))


def test_the_relay_sandbox_is_frozen_and_keyword_only() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        BOX.hub = Path("/x")  # type: ignore[misc]
    values = [getattr(BOX, f.name) for f in dataclasses.fields(RelaySandbox)]
    with pytest.raises(TypeError):
        RelaySandbox(*values)  # type: ignore[misc]


def test_the_git_environment() -> None:
    assert dict(sandbox.RELAY_GIT_ENV) == {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    assert sandbox.XCODE_SELECT == "/usr/bin/xcode-select"
    assert sandbox.RELAY_SOCKET_NAME == "relay.sock"


# --- relay_sandbox ---------------------------------------------------------------


class XcodeSelect:
    def __init__(self, result: object) -> None:
        self.result = result
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(
        self, argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kwargs))
        if isinstance(self.result, BaseException):
            raise self.result
        assert isinstance(self.result, subprocess.CompletedProcess)
        return self.result


def done(code: int, out: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["xcode-select"], code, out, "")


def collect(tmp_path: Path, **overrides: object) -> RelaySandbox:
    home = tmp_path / "home" / ".rota"
    kwargs: dict[str, object] = {
        "rota_home": home,
        "hub": tmp_path / "hub",
        "targets": {"zeta": tmp_path / "z", "alpha": tmp_path / "a"},
        "state_db": home / "state.db",
        "version_files": [home / "agents.json", home / "latest.json"],
        "relay_dir": home / "relay",
        "config_file": home / "config",
        "claude": None,
        "tmux": "/usr/bin/true",
        "run": XcodeSelect(done(0, "/Library/Developer/CommandLineTools\n")),
    }
    kwargs.update(overrides)
    return sandbox.relay_sandbox(**kwargs)  # type: ignore[arg-type]


def test_relay_sandbox_collects_the_parameters(tmp_path: Path) -> None:
    run = XcodeSelect(done(0, "/Library/Developer/CommandLineTools\n"))
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.symlink_to("/usr/bin/true")
    box = collect(tmp_path, run=run, claude=claude)
    home = (tmp_path / "home" / ".rota").resolve()
    assert box == RelaySandbox(
        python_exe=Path(sys.executable),
        python_real=Path(os.path.realpath(sys.executable)),
        python_env=Path(sys.prefix).resolve(),
        python_base=Path(sys.base_prefix).resolve(),
        package=Path(rota.__file__).resolve().parent.parent,
        hub=(tmp_path / "hub").resolve(),
        repos=((tmp_path / "a").resolve(), (tmp_path / "z").resolve()),
        runtime_dirs=(home / "alpha", home / "zeta"),
        state_db=home / "state.db",
        version_files=(home / "agents.json", home / "latest.json"),
        relay_dir=home / "relay",
        config_file=home / "config",
        secrets_dir=home / "secrets",
        clt=Path("/Library/Developer/CommandLineTools").resolve(),
        claude=claude,
        claude_real=Path(os.path.realpath("/usr/bin/true")),
        tmux=Path("/usr/bin/true"),
        tmux_real=Path(os.path.realpath("/usr/bin/true")),
        tmux_prefix=Path("/usr").resolve(),
    )
    assert run.calls == [
        (
            ["/usr/bin/xcode-select", "-p"],
            {"capture_output": True, "text": True, "timeout": 10},
        )
    ]


@pytest.mark.parametrize(
    "result",
    [
        done(2, "/Library/Developer/CommandLineTools\n"),
        done(0, "Developer\n"),
        done(0, ""),
        FileNotFoundError(2, "missing"),
        subprocess.TimeoutExpired(["xcode-select"], 10),
    ],
    ids=["exit", "relative", "empty", "missing", "timeout"],
)
def test_relay_sandbox_drops_the_clt_it_cannot_find(
    tmp_path: Path, result: object
) -> None:
    assert collect(tmp_path, run=XcodeSelect(result)).clt is None


def test_relay_sandbox_finds_tmux_on_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/true")
    box = collect(tmp_path, tmux=None)
    assert box.tmux == Path("/usr/bin/true")


def test_relay_sandbox_without_tmux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    box = collect(tmp_path, tmux=None)
    assert (box.tmux, box.tmux_real, box.tmux_prefix) == (None, None, None)


def test_relay_sandbox_refuses_a_relative_tmux(tmp_path: Path) -> None:
    with pytest.raises(SandboxError):
        collect(tmp_path, tmux="bin/tmux")


def test_relay_sandbox_refuses_a_broad_tmux_prefix(tmp_path: Path) -> None:
    tmux = tmp_path / "home" / "bin" / "tmux"
    tmux.parent.mkdir(parents=True)
    tmux.symlink_to("/usr/bin/true")
    with pytest.raises(SandboxError):
        collect(tmp_path, tmux=str(tmux), rota_home=tmp_path / "home" / ".rota")


def test_relay_sandbox_refuses_a_relative_claude(tmp_path: Path) -> None:
    with pytest.raises(SandboxError):
        collect(tmp_path, claude=Path("bin/claude"))


def test_relay_sandbox_without_claude(tmp_path: Path) -> None:
    box = collect(tmp_path)
    assert (box.claude, box.claude_real) == (None, None)
