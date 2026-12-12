"""The workspace server's sandbox profile and its parameters (m-ws-profile).

The real sandbox-exec checks of the profile are in test_sandbox_real.py.
"""

import dataclasses
import hashlib
import os
import re
import shutil
import stat
import sys
from pathlib import Path

import pytest

import rota
from rota import sandbox
from rota.sandbox import SandboxError, WorkspaceSandbox

PARAMS = [
    "PYTHON_EXE",
    "PYTHON_REAL",
    "PYTHON_ENV",
    "PYTHON_BASE",
    "PACKAGE",
    "TMUX",
    "TMUX_REAL",
    "TMUX_PREFIX",
    "CERT_FILE",
    "KEY_FILE",
    "ALLOW_LIST",
    "TAILSCALE_PROOF",
    "STATE_DIR",
    "TMUX_SOCKET",
    "RELAY_SOCKET",
    "LISTEN",
    "LOCALAPI",
]

BOX = WorkspaceSandbox(
    python_exe=Path("/py/bin/python"),
    python_real=Path("/py/real/python3.14"),
    python_env=Path("/py"),
    python_base=Path("/py/base"),
    package=Path("/py/lib/site-packages"),
    tmux=Path("/usr/local/bin/tmux"),
    tmux_real=Path("/usr/local/Cellar/tmux/3.8/bin/tmux"),
    tmux_prefix=Path("/usr/local"),
    cert_file=Path("/etc/rota/ws.crt"),
    key_file=Path("/etc/rota/ws.key"),
    allow_list=Path("/var/rota/devices.json"),
    tailscale_proof=Path("/Library/Tailscale/sameuserproof-41112"),
    state_dir=Path("/home/u/.rota/workspace"),
    tmux_socket=Path("/home/u/.rota/workspace/tmux.sock"),
    relay_socket=Path("/home/u/.rota/relay/relay.sock"),
    listen_port=9443,
    localapi_port=41112,
)

PATH_FIELDS = [f.name for f in dataclasses.fields(WorkspaceSandbox) if f.type is Path]


# --- the profile text ------------------------------------------------------------


def test_the_profile_denies_by_default() -> None:
    profile = sandbox.WORKSPACE_PROFILE
    assert profile.startswith('(version 1)\n(deny default)\n(import "system.sb")\n')
    assert "(allow default)" not in profile


def test_the_profile_uses_exactly_these_parameters() -> None:
    used = re.findall(r'\(param "([A-Z_]+)"\)', sandbox.WORKSPACE_PROFILE)
    assert sorted(set(used)) == sorted(PARAMS)


def test_the_profile_opens_the_network_only_for_its_parameters() -> None:
    lines = [
        line.strip()
        for line in sandbox.WORKSPACE_PROFILE.splitlines()
        if "network" in line
    ]
    assert lines == [
        '(allow network-bind network-inbound (local tcp (param "LISTEN")))',
        '(allow network-outbound (remote tcp (param "LOCALAPI")))',
        "(allow network-outbound (remote unix-socket"
        ' (path-literal (param "TMUX_SOCKET"))))',
        "(allow network-outbound (remote unix-socket"
        ' (path-literal (param "RELAY_SOCKET"))))',
    ]


# A framework build's bin/python3.14 runs this file again (ci-macos, 12-09).
FRAMEWORK_APP = "/Resources/Python.app/Contents/MacOS/Python"
FRAMEWORK_EXEC = f'(literal (string-append (param "PYTHON_BASE") "{FRAMEWORK_APP}"))'


def test_the_profile_runs_only_python_and_tmux() -> None:
    profile = sandbox.WORKSPACE_PROFILE
    start = profile.index("(allow process-exec")
    block = profile[start : profile.index(")))", start) + 3]
    assert re.findall(r'\(param "([A-Z_]+)"\)', block) == [
        "PYTHON_EXE",
        "PYTHON_REAL",
        "PYTHON_BASE",
        "TMUX",
        "TMUX_REAL",
    ]
    assert re.findall(r'"(/[^"]+)"', block) == [FRAMEWORK_APP]
    assert f'  (literal (param "PYTHON_REAL"))\n  {FRAMEWORK_EXEC}\n' in block
    assert profile.count("process-exec") == 1
    assert "/bin/sh" not in profile
    assert "with no-sandbox" not in profile


def test_the_profile_writes_only_the_state_directory_and_devices() -> None:
    writes = [
        line.strip()
        for line in sandbox.WORKSPACE_PROFILE.splitlines()
        if "file-write" in line
    ]
    assert writes == [
        '(allow file-read* file-write* (subpath (param "STATE_DIR")))',
        "(deny file-write*",
        '(allow file-write* (literal "/dev/null"))',
        "(allow file-read* file-write* file-ioctl",
    ]


def test_the_profile_never_names_the_rota_config_or_secrets() -> None:
    profile = sandbox.WORKSPACE_PROFILE
    assert ".rota" not in profile
    assert "HOME" not in profile


# --- wrap_workspace --------------------------------------------------------------


def test_wrap_workspace_passes_every_parameter_in_order() -> None:
    argv = ["/py/bin/python", "-m", "rota.workspace", "--port", "9443"]
    assert sandbox.wrap_workspace(argv, BOX, executable="/usr/bin/sandbox-exec") == [
        "/usr/bin/sandbox-exec",
        "-p",
        sandbox.WORKSPACE_PROFILE,
        "-D",
        "PYTHON_EXE=/py/bin/python",
        "-D",
        "PYTHON_REAL=/py/real/python3.14",
        "-D",
        "PYTHON_ENV=/py",
        "-D",
        "PYTHON_BASE=/py/base",
        "-D",
        "PACKAGE=/py/lib/site-packages",
        "-D",
        "TMUX=/usr/local/bin/tmux",
        "-D",
        "TMUX_REAL=/usr/local/Cellar/tmux/3.8/bin/tmux",
        "-D",
        "TMUX_PREFIX=/usr/local",
        "-D",
        "CERT_FILE=/etc/rota/ws.crt",
        "-D",
        "KEY_FILE=/etc/rota/ws.key",
        "-D",
        "ALLOW_LIST=/var/rota/devices.json",
        "-D",
        "TAILSCALE_PROOF=/Library/Tailscale/sameuserproof-41112",
        "-D",
        "STATE_DIR=/home/u/.rota/workspace",
        "-D",
        "TMUX_SOCKET=/home/u/.rota/workspace/tmux.sock",
        "-D",
        "RELAY_SOCKET=/home/u/.rota/relay/relay.sock",
        "-D",
        "LISTEN=*:9443",
        "-D",
        "LOCALAPI=localhost:41112",
        *argv,
    ]


def test_wrap_workspace_does_not_resolve_paths(tmp_path: Path) -> None:
    link = tmp_path / "python"
    link.symlink_to(sys.executable)
    box = dataclasses.replace(BOX, python_exe=link)
    wrapped = sandbox.wrap_workspace([], box, executable="/x")
    assert f"PYTHON_EXE={link}" in wrapped


@pytest.mark.parametrize("name", PATH_FIELDS)
def test_wrap_workspace_refuses_a_relative_path(name: str) -> None:
    box = dataclasses.replace(BOX, **{name: Path("relative/x")})
    with pytest.raises(SandboxError):
        sandbox.wrap_workspace(["/py/bin/python"], box, executable="/x")


@pytest.mark.parametrize("name", ["listen_port", "localapi_port"])
@pytest.mark.parametrize("port", [0, 65536, -1, True, "9443", 9443.0])
def test_wrap_workspace_refuses_a_bad_port(name: str, port: object) -> None:
    box = dataclasses.replace(BOX, **{name: port})
    with pytest.raises(SandboxError):
        sandbox.wrap_workspace(["/py/bin/python"], box, executable="/x")


def test_wrap_workspace_takes_the_port_bounds() -> None:
    box = dataclasses.replace(BOX, listen_port=1, localapi_port=65535)
    wrapped = sandbox.wrap_workspace([], box, executable="/x")
    assert wrapped[-4:] == ["-D", "LISTEN=*:1", "-D", "LOCALAPI=localhost:65535"]


def test_the_workspace_sandbox_is_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        BOX.listen_port = 1  # type: ignore[misc]


def test_the_workspace_sandbox_takes_keywords_only() -> None:
    values = [getattr(BOX, f.name) for f in dataclasses.fields(WorkspaceSandbox)]
    with pytest.raises(TypeError):
        WorkspaceSandbox(*values)  # type: ignore[misc]


def test_the_profile_keeps_its_own_trust_files_read_only() -> None:
    profile = sandbox.WORKSPACE_PROFILE
    state = profile.index(
        '(allow file-read* file-write* (subpath (param "STATE_DIR")))'
    )
    deny = profile.index(
        "(deny file-write*\n"
        '  (literal (param "ALLOW_LIST"))\n'
        '  (literal (param "CERT_FILE"))\n'
        '  (literal (param "KEY_FILE")))'
    )
    # A later rule wins in a sandbox profile: the deny must follow the allow.
    assert state < deny


# --- workspace_sandbox -----------------------------------------------------------


@pytest.fixture
def tailscale(tmp_path: Path) -> Path:
    path = tmp_path / "Tailscale"
    path.mkdir()
    (path / "ipnport").symlink_to("41112")
    return path


def collect(tmp_path: Path, tailscale: Path, **overrides: object) -> WorkspaceSandbox:
    kwargs: dict[str, object] = {
        "rota_home": tmp_path / "rota-home",
        "cert_file": Path("/etc/rota/ws.crt"),
        "key_file": Path("/etc/rota/ws.key"),
        "allow_list": Path("/var/rota/devices.json"),
        "listen_port": 9443,
        "tailscale_dir": tailscale,
        "tmux": "/opt/local/bin/tmux",
    }
    kwargs.update(overrides)
    return sandbox.workspace_sandbox(**kwargs)  # type: ignore[arg-type]


def test_workspace_sandbox_collects_the_parameters(
    tmp_path: Path, tailscale: Path
) -> None:
    box = collect(tmp_path, tailscale)
    state = (tmp_path / "rota-home" / "workspace").resolve()
    assert box == WorkspaceSandbox(
        python_exe=Path(sys.executable),
        python_real=Path(os.path.realpath(sys.executable)),
        python_env=Path(sys.prefix).resolve(),
        python_base=Path(sys.base_prefix).resolve(),
        package=Path(rota.__file__).resolve().parent.parent,
        tmux=Path("/opt/local/bin/tmux"),
        tmux_real=Path(os.path.realpath("/opt/local/bin/tmux")),
        tmux_prefix=Path("/opt/local").resolve(),
        cert_file=Path("/etc/rota/ws.crt").resolve(),
        key_file=Path("/etc/rota/ws.key").resolve(),
        allow_list=Path("/var/rota/devices.json").resolve(),
        tailscale_proof=tailscale.resolve() / "sameuserproof-41112",
        state_dir=state,
        tmux_socket=(tmp_path / "rota-home").resolve() / "tmux" / "workspace.sock",
        relay_socket=(tmp_path / "rota-home").resolve() / "relay" / "relay.sock",
        listen_port=9443,
        localapi_port=41112,
    )


def test_workspace_sandbox_resolves_the_trust_files_behind_a_link(
    tmp_path: Path, tailscale: Path
) -> None:
    # The profile denies writes to these paths inside the writable state
    # directory. It matches resolved paths, so a link in the configured path
    # would leave the deny without effect (PR #923 review).
    rota_home = tmp_path / "rota-home"
    state = rota_home / "workspace"
    state.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(state)
    (tmp_path / "home-link").symlink_to(rota_home)
    box = collect(
        tmp_path,
        tailscale,
        rota_home=tmp_path / "home-link",
        cert_file=link / "cert.pem",
        key_file=link / "key.pem",
        allow_list=link / "devices.json",
    )
    real = state.resolve()
    assert box.state_dir == real
    assert box.cert_file == real / "cert.pem"
    assert box.key_file == real / "key.pem"
    assert box.allow_list == real / "devices.json"
    tailscale_link = tmp_path / "tailscale-link"
    tailscale_link.symlink_to(tailscale)
    linked = collect(tmp_path, tailscale_link)
    assert linked.tailscale_proof == tailscale.resolve() / "sameuserproof-41112"


def test_workspace_sandbox_makes_a_private_state_directory(
    tmp_path: Path, tailscale: Path
) -> None:
    box = collect(tmp_path, tailscale)
    assert box.state_dir.is_dir()
    assert stat.S_IMODE(box.state_dir.stat().st_mode) == 0o700


def test_workspace_sandbox_keeps_an_existing_state_directory(
    tmp_path: Path, tailscale: Path
) -> None:
    state = tmp_path / "rota-home" / "workspace"
    state.mkdir(parents=True)
    (state / "keep").write_text("x", encoding="utf-8")
    box = collect(tmp_path, tailscale)
    assert (box.state_dir / "keep").read_text(encoding="utf-8") == "x"


def test_workspace_sandbox_follows_a_tmux_link(tmp_path: Path, tailscale: Path) -> None:
    prefix = tmp_path / "brew"
    real = prefix / "Cellar" / "tmux" / "3.8" / "bin" / "tmux"
    real.parent.mkdir(parents=True)
    real.write_text("", encoding="utf-8")
    (prefix / "bin").mkdir()
    (prefix / "bin" / "tmux").symlink_to(real)
    box = collect(tmp_path, tailscale, tmux=str(prefix / "bin" / "tmux"))
    assert box.tmux == prefix / "bin" / "tmux"
    assert box.tmux_real == real.resolve()
    assert box.tmux_prefix == prefix.resolve()


def test_workspace_sandbox_finds_tmux_on_the_path(
    tmp_path: Path, tailscale: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def which(name: str, *args: object, **kwargs: object) -> str:
        asked.append(name)
        return "/opt/local/bin/tmux"

    monkeypatch.setattr(shutil, "which", which)
    box = collect(tmp_path, tailscale, tmux=None)
    assert asked == ["tmux"]
    assert box.tmux == Path("/opt/local/bin/tmux")


@pytest.mark.parametrize("found", [None, "tmux", "bin/tmux"])
def test_workspace_sandbox_needs_an_absolute_tmux(
    tmp_path: Path,
    tailscale: Path,
    monkeypatch: pytest.MonkeyPatch,
    found: str | None,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda *a, **k: found)
    with pytest.raises(SandboxError):
        collect(tmp_path, tailscale, tmux=None)
    if found is not None:
        with pytest.raises(SandboxError):
            collect(tmp_path, tailscale, tmux=found)


def test_workspace_sandbox_does_not_read_the_password(
    tmp_path: Path, tailscale: Path
) -> None:
    proof = tailscale / "sameuserproof-41112"
    proof.write_text("pw", encoding="utf-8")
    proof.chmod(0)
    try:
        box = collect(tmp_path, tailscale)
    finally:
        proof.chmod(0o600)
    assert box.tailscale_proof == proof


@pytest.mark.parametrize(
    "target", ["SECRET-port", "0", "65536", "123456", "", "41112 ", "+4111", "４１"]
)
def test_workspace_sandbox_refuses_a_bad_port_link(tmp_path: Path, target: str) -> None:
    tailscale = tmp_path / "Tailscale"
    tailscale.mkdir()
    if target:
        (tailscale / "ipnport").symlink_to(target)
    else:
        (tailscale / "ipnport").write_text("41112", encoding="utf-8")
    with pytest.raises(SandboxError) as caught:
        collect(tmp_path, tailscale)
    assert "SECRET" not in str(caught.value)


def test_workspace_sandbox_refuses_a_missing_tailscale(tmp_path: Path) -> None:
    with pytest.raises(SandboxError):
        collect(tmp_path, tmp_path / "no-tailscale")
    empty = tmp_path / "Tailscale-empty"
    empty.mkdir()
    with pytest.raises(SandboxError):
        collect(tmp_path, empty)


def test_workspace_sandbox_keeps_the_link_text_in_the_password_name(
    tmp_path: Path,
) -> None:
    tailscale = tmp_path / "Tailscale"
    tailscale.mkdir()
    (tailscale / "ipnport").symlink_to("01")
    box = collect(tmp_path, tailscale)
    assert box.localapi_port == 1
    assert box.tailscale_proof == tailscale / "sameuserproof-01"


@pytest.mark.parametrize("where", ["root", "home", "rota_home", "above_rota_home"])
def test_workspace_sandbox_refuses_a_tmux_prefix_over_private_files(
    tmp_path: Path,
    tailscale: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    home = tmp_path / "home"
    rota_home = home / ".rota"
    monkeypatch.setenv("HOME", str(home))
    prefix = {
        "root": Path("/"),
        "home": home,
        "rota_home": rota_home,
        "above_rota_home": tmp_path,
    }[where]
    tmux = str(prefix / "bin" / "tmux")
    with pytest.raises(SandboxError):
        collect(tmp_path, tailscale, rota_home=rota_home, tmux=tmux)


def test_workspace_sandbox_takes_a_tmux_prefix_beside_home(
    tmp_path: Path, tailscale: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    tmux = str(tmp_path / "opt" / "bin" / "tmux")
    box = collect(tmp_path, tailscale, rota_home=home / ".rota", tmux=tmux)
    assert box.tmux_prefix == (tmp_path / "opt").resolve()


def test_workspace_sandbox_takes_the_port_bounds(tmp_path: Path) -> None:
    for port in ("1", "65535"):
        tailscale = tmp_path / f"Tailscale-{port}"
        tailscale.mkdir()
        (tailscale / "ipnport").symlink_to(port)
        box = collect(tmp_path, tailscale)
        assert box.localapi_port == int(port)
        assert box.tailscale_proof == tailscale / f"sameuserproof-{port}"


def test_the_tailscale_directory() -> None:
    assert sandbox.TAILSCALE_DIR == Path("/Library/Tailscale")


# m-relay-restart-dedupe: no noqa over the whole profile, same rules.

PROFILE_DIGEST = "a3e6e25b96b8f9653eca43828cef7a571cba6f52527ff3e2296f8c18d0ffd91b"


def test_the_sandbox_module_has_no_line_length_noqa() -> None:
    source = Path(sandbox.__file__).read_text(encoding="utf-8")
    assert "noqa: E501" not in source


def test_the_workspace_profile_rules_are_unchanged() -> None:
    normalized = " ".join(sandbox.WORKSPACE_PROFILE.split())
    digest = hashlib.sha256(normalized.encode()).hexdigest()
    assert digest == PROFILE_DIGEST
