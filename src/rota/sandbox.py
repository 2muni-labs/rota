"""The macOS sandbox-exec profile that gate commands run under.

The profile was fixed by measurement on macOS 15.8.1 (24H32) on 2026-11-12 and
extended on 2026-11-13. It blocks the network, writes outside the worktree and the
per-command TMPDIR, writes to the worktree's .git file and .venv, reads of
credential paths and the keychain, and starting processes outside the sandbox
through launchd, LaunchServices or AppleEvents. The full test suite passes under it.
Measure again after a macOS update (execution design, chapter 6).
"""

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import rota

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
FAKE_ENV = "ROTA_FAKE_SANDBOX_EXEC"
CHECK_COMMAND = "/usr/bin/true"
CHECK_TIMEOUT_SEC = 30

PROFILE = """\
(version 1)
(allow default)

(deny network*)

(deny file-write*)
(allow file-write*
  (subpath (param "WORKTREE"))
  (subpath (param "TMPDIR"))
  (literal "/dev/null")
  (literal "/dev/zero")
  (literal "/dev/tty")
  (literal "/dev/dtracehelper")
  (regex #"^/dev/fd/[0-9]+$")
  (regex #"^/dev/ttys[0-9]+$"))

(deny file-read* file-write*
  (subpath (string-append (param "HOME") "/.rota/secrets"))
  (literal (string-append (param "HOME") "/.rota/config"))
  (subpath (string-append (param "HOME") "/.ssh"))
  (subpath (string-append (param "HOME") "/.config/gh"))
  (subpath (string-append (param "HOME") "/.codex"))
  (subpath (string-append (param "HOME") "/.claude"))
  (literal (string-append (param "HOME") "/.claude.json"))
  (subpath (string-append (param "HOME") "/Library/Keychains"))
  (subpath "/Library/Keychains"))

(deny mach-lookup
  (global-name "com.apple.SecurityServer")
  (global-name "com.apple.securityd")
  (global-name "com.apple.securityd.xpc")
  (global-name "com.apple.security.agent")
  (global-name "com.apple.trustd.agent"))

(allow process-exec (literal "/bin/ps") (with no-sandbox))

(deny file-write*
  (literal (string-append (param "WORKTREE") "/.git"))
  (subpath (string-append (param "WORKTREE") "/.venv")))

(deny file-read* file-write*
  (literal (string-append (param "HOME") "/.git-credentials"))
  (subpath (string-append (param "HOME") "/.config/git/credentials"))
  (literal (string-append (param "HOME") "/.netrc"))
  (subpath (string-append (param "HOME") "/.aws"))
  (subpath (string-append (param "HOME") "/.docker"))
  (literal (string-append (param "HOME") "/.npmrc"))
  (literal (string-append (param "HOME") "/.pypirc"))
  (subpath (string-append (param "HOME") "/.kube"))
  (subpath (string-append (param "HOME") "/.gnupg"))
  (subpath (string-append (param "HOME") "/.config/gcloud"))
  (subpath (string-append (param "HOME") "/.azure"))
  (subpath (string-append (param "HOME") "/.config/hub"))
  (subpath (string-append (param "HOME") "/.config/glab-cli"))
  (subpath (string-append (param "HOME") "/.cargo/credentials"))
  (literal (string-append (param "HOME") "/.cargo/credentials.toml"))
  (literal (string-append (param "HOME") "/.gem/credentials"))
  (subpath (string-append (param "HOME") "/.terraform.d"))
  (literal (string-append (param "HOME") "/.vault-token"))
  (literal (string-append (param "HOME") "/.pgpass"))
  (literal (string-append (param "HOME") "/.boto"))
  (literal (string-append (param "HOME") "/.s3cfg"))
  (subpath (string-append (param "HOME") "/.password-store"))
  (subpath (string-append (param "HOME") "/.config/op"))
  (subpath (string-append (param "HOME") "/.huggingface"))
  (subpath (string-append (param "HOME") "/.cache/huggingface")))

(deny appleevent-send)

(deny mach-lookup
  (global-name "com.apple.coreservices.launchservicesd")
  (global-name "com.apple.coreservices.quarantine-resolver")
  (global-name "com.apple.lsd.mapdb")
  (global-name "com.apple.lsd.modifydb")
  (global-name "com.apple.lsd.open")
  (global-name "com.apple.lsd.xpc"))

(deny process-exec
  (literal "/usr/bin/open")
  (literal "/usr/bin/osascript")
  (literal "/bin/launchctl"))
"""


class SandboxError(Exception):
    """The gate sandbox cannot start."""


def executable(environ: Mapping[str, str] | None = None) -> str:
    """Return sandbox-exec's path; fake agent mode may name a stand-in."""
    env = os.environ if environ is None else environ
    if env.get("ROTA_FAKE_AGENTS") == "1" and env.get(FAKE_ENV):
        return env[FAKE_ENV]
    return SANDBOX_EXEC


def wrap(
    argv: Sequence[str],
    *,
    executable: str,
    worktree: Path,
    tmpdir: Path,
    home: Path,
) -> list[str]:
    """Return argv run under the profile, with resolved paths as its parameters."""
    return [
        executable,
        "-p",
        PROFILE,
        "-D",
        f"WORKTREE={worktree.resolve()}",
        "-D",
        f"TMPDIR={tmpdir.resolve()}",
        "-D",
        f"HOME={home.resolve()}",
        *argv,
    ]


def check(*, executable: str, worktree: Path, tmpdir: Path, home: Path) -> None:
    """Start the profile once on a no-op command; raise SandboxError if it cannot."""
    argv = wrap(
        [CHECK_COMMAND],
        executable=executable,
        worktree=worktree,
        tmpdir=tmpdir,
        home=home,
    )
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=CHECK_TIMEOUT_SEC,
        )
    except OSError as exc:
        detail = str(exc).splitlines()[0]
        raise SandboxError(f"샌드박스 실행 불가: {detail}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"샌드박스 점검 시간 초과: {CHECK_TIMEOUT_SEC}초") from exc
    if result.returncode != 0:
        lines = result.stderr.splitlines()
        detail = f": {lines[0]}" if lines else ""
        raise SandboxError(f"샌드박스 점검 종료 코드 {result.returncode}{detail}")


# The workspace server's profile (security design chapter 5, m-ws-profile).
# Deny by default; measured on macOS 15.8.3 on 2026-12-10 with Python 3.14.8 and
# tmux 3.8. The server binds only LISTEN, connects only to LOCALAPI and the
# dedicated tmux socket, reads only Python, the rota package, its certificate,
# key, allow list and the LocalAPI password, and writes only STATE_DIR, never its
# own allow list, certificate or key even when they sit inside STATE_DIR.
WORKSPACE_PROFILE = """\
(version 1)
(deny default)
(import "system.sb")

(allow process-fork)
(allow signal (target self))
(allow sysctl-read)
(allow file-read-metadata)

(allow file-read*
  (subpath (param "PYTHON_BASE"))
  (subpath (param "PYTHON_ENV"))
  (subpath (param "PACKAGE"))
  (literal (param "CERT_FILE"))
  (literal (param "KEY_FILE"))
  (literal (param "ALLOW_LIST"))
  (literal (param "TAILSCALE_PROOF"))
  (literal "/dev/urandom")
  (literal "/dev/random")
  (literal "/dev/null"))
(allow process-exec
  (literal (param "PYTHON_EXE"))
  (literal (param "PYTHON_REAL"))
  (literal (param "TMUX"))
  (literal (param "TMUX_REAL")))
(allow file-read* (subpath (param "TMUX_PREFIX")))

(allow file-read* file-write* (subpath (param "STATE_DIR")))
(deny file-write*
  (literal (param "ALLOW_LIST"))
  (literal (param "CERT_FILE"))
  (literal (param "KEY_FILE")))
(allow file-write* (literal "/dev/null"))

(allow file-read* file-write* file-ioctl
  (literal "/dev/ptmx")
  (regex #"^/dev/ttys[0-9]+$"))
(allow pseudo-tty)

(allow network-bind network-inbound (local tcp (param "LISTEN")))
(allow network-outbound (remote tcp (param "LOCALAPI")))
(allow network-outbound (remote unix-socket (path-literal (param "TMUX_SOCKET"))))
(allow system-socket)
"""

TAILSCALE_DIR = Path("/Library/Tailscale")


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceSandbox:
    """The parameters of WORKSPACE_PROFILE for one server start."""

    python_exe: Path
    python_real: Path
    python_env: Path
    python_base: Path
    package: Path
    tmux: Path
    tmux_real: Path
    tmux_prefix: Path
    cert_file: Path
    key_file: Path
    allow_list: Path
    tailscale_proof: Path
    state_dir: Path
    tmux_socket: Path
    relay_socket: Path
    listen_port: int
    localapi_port: int


def wrap_workspace(
    argv: Sequence[str], box: WorkspaceSandbox, *, executable: str
) -> list[str]:
    """Return argv run under WORKSPACE_PROFILE with box as its parameters."""
    paths = [
        ("PYTHON_EXE", box.python_exe),
        ("PYTHON_REAL", box.python_real),
        ("PYTHON_ENV", box.python_env),
        ("PYTHON_BASE", box.python_base),
        ("PACKAGE", box.package),
        ("TMUX", box.tmux),
        ("TMUX_REAL", box.tmux_real),
        ("TMUX_PREFIX", box.tmux_prefix),
        ("CERT_FILE", box.cert_file),
        ("KEY_FILE", box.key_file),
        ("ALLOW_LIST", box.allow_list),
        ("TAILSCALE_PROOF", box.tailscale_proof),
        ("STATE_DIR", box.state_dir),
        ("TMUX_SOCKET", box.tmux_socket),
    ]
    for name, path in paths:
        if not isinstance(path, Path) or not path.is_absolute():
            raise SandboxError(f"작업공간 샌드박스 경로가 절대 경로가 아닙니다: {name}")
    for name, port in (("LISTEN", box.listen_port), ("LOCALAPI", box.localapi_port)):
        if type(port) is not int or not 1 <= port <= 65535:
            raise SandboxError(f"작업공간 샌드박스 포트가 잘못되었습니다: {name}")
    params = [f"{name}={path}" for name, path in paths]
    params.append(f"LISTEN=*:{box.listen_port}")
    params.append(f"LOCALAPI=localhost:{box.localapi_port}")
    wrapped = [executable, "-p", WORKSPACE_PROFILE]
    for param in params:
        wrapped += ["-D", param]
    return [*wrapped, *argv]


def _localapi(tailscale_dir: Path) -> tuple[int, str]:
    """Return the LocalAPI port and its link text from tailscale_dir/ipnport."""
    try:
        text = os.readlink(tailscale_dir / "ipnport")
    except OSError as exc:
        raise SandboxError("Tailscale LocalAPI 포트 링크를 읽지 못했습니다") from exc
    if re.fullmatch(r"[0-9]{1,5}", text, flags=re.ASCII) is None:
        raise SandboxError("Tailscale LocalAPI 포트 링크의 형식이 잘못되었습니다")
    port = int(text)
    if not 1 <= port <= 65535:
        raise SandboxError("Tailscale LocalAPI 포트가 범위를 벗어났습니다")
    return port, text


def workspace_sandbox(
    *,
    rota_home: Path,
    cert_file: Path,
    key_file: Path,
    allow_list: Path,
    listen_port: int,
    tailscale_dir: Path = TAILSCALE_DIR,
    tmux: str | None = None,
) -> WorkspaceSandbox:
    """Collect the profile parameters outside the sandbox, for rota workspace serve."""
    found = shutil.which("tmux") if tmux is None else tmux
    if not found or not Path(found).is_absolute():
        raise SandboxError("tmux의 절대 경로를 찾지 못했습니다")
    tmux_path = Path(found)
    tmux_prefix = tmux_path.parent.parent.resolve()
    private = [rota_home.resolve(), Path.home().resolve()]
    if tmux_prefix == Path("/") or any(
        tmux_prefix == path or tmux_prefix in path.parents for path in private
    ):
        raise SandboxError("tmux 설치 접두사가 너무 넓습니다")
    localapi_port, link = _localapi(tailscale_dir)
    state = rota_home / "workspace"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_dir = state.resolve()
    return WorkspaceSandbox(
        python_exe=Path(sys.executable),
        python_real=Path(os.path.realpath(sys.executable)),
        python_env=Path(sys.prefix).resolve(),
        python_base=Path(sys.base_prefix).resolve(),
        package=Path(rota.__file__).resolve().parent.parent,
        tmux=tmux_path,
        tmux_real=Path(os.path.realpath(tmux_path)),
        tmux_prefix=tmux_prefix,
        # The profile matches resolved paths: an unresolved path behind a link
        # would leave the write deny on the trust files without effect.
        cert_file=cert_file.resolve(),
        key_file=key_file.resolve(),
        allow_list=allow_list.resolve(),
        tailscale_proof=tailscale_dir.resolve() / f"sameuserproof-{link}",
        state_dir=state_dir,
        tmux_socket=state_dir / "tmux.sock",
        listen_port=listen_port,
        localapi_port=localapi_port,
    )


# The contract relay's profile (security design chapter 5, m-relay-profile,
# technical design 4.15). Measured on macOS 15.8.3 on 2026-12-10.
RELAY_GIT_ENV: Final[Mapping[str, str]] = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}
XCODE_SELECT: Final = "/usr/bin/xcode-select"
RELAY_SOCKET_NAME: Final = "relay.sock"


@dataclass(frozen=True, slots=True, kw_only=True)
class RelaySandbox:
    """The parameters of the relay profile for one relay start."""

    python_exe: Path
    python_real: Path
    python_env: Path
    python_base: Path
    package: Path
    hub: Path
    repos: tuple[Path, ...]
    runtime_dirs: tuple[Path, ...]
    state_db: Path
    version_files: tuple[Path, ...]
    relay_dir: Path
    config_file: Path
    secrets_dir: Path
    clt: Path | None
    claude: Path | None
    claude_real: Path | None
    tmux: Path | None
    tmux_real: Path | None
    tmux_prefix: Path | None


def relay_profile(box: RelaySandbox) -> str:
    """Return the relay profile text for box; every path is a parameter."""
    raise NotImplementedError


def wrap_relay(argv: Sequence[str], box: RelaySandbox, *, executable: str) -> list[str]:
    """Return argv run under the relay profile with box as its parameters."""
    raise NotImplementedError


def relay_sandbox(
    *,
    rota_home: Path,
    hub: Path,
    targets: Mapping[str, Path],
    state_db: Path,
    version_files: Sequence[Path],
    relay_dir: Path,
    config_file: Path,
    claude: Path | None,
    tmux: str | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> RelaySandbox:
    """Collect the relay profile parameters outside the sandbox."""
    raise NotImplementedError
