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
from rota.terminal import workspace_socket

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
# A framework build's bin/python3.14 re-executes the executable inside Python.app.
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
  (literal (string-append (param "PYTHON_BASE") \
"/Resources/Python.app/Contents/MacOS/Python"))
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
(allow network-outbound (remote unix-socket (path-literal (param "RELAY_SOCKET"))))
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
        ("RELAY_SOCKET", box.relay_socket),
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
        tmux_socket=workspace_socket(rota_home.resolve()),
        relay_socket=rota_home.resolve() / "relay" / RELAY_SOCKET_NAME,
        listen_port=listen_port,
        localapi_port=localapi_port,
    )


# The contract relay's profile (security design chapter 5, m-relay-profile,
# technical design 4.15). Measured on macOS 15.8.3 on 2026-12-10.
# A framework build's bin/python3.14 re-executes the executable inside Python.app.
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


def _relay_params(box: RelaySandbox) -> list[tuple[str, Path]]:
    """Return the relay profile parameters of box in order; refuse a bad box."""
    if not box.repos:
        raise SandboxError("중계기 샌드박스의 저장소 목록이 비어 있습니다: REPO_0")
    if not box.runtime_dirs:
        raise SandboxError(
            "중계기 샌드박스의 런타임 디렉터리 목록이 비어 있습니다: RUNTIME_0"
        )
    if (box.claude is None) != (box.claude_real is None):
        raise SandboxError(
            "중계기 샌드박스의 claude 경로 짝이 맞지 않습니다: CLAUDE, CLAUDE_REAL"
        )
    tmux = (box.tmux, box.tmux_real, box.tmux_prefix)
    if any(path is None for path in tmux) and any(path is not None for path in tmux):
        raise SandboxError(
            "중계기 샌드박스의 tmux 경로 짝이 맞지 않습니다: "
            "TMUX, TMUX_REAL, TMUX_PREFIX"
        )
    params: list[tuple[str, object]] = [
        ("PYTHON_EXE", box.python_exe),
        ("PYTHON_REAL", box.python_real),
        ("PYTHON_ENV", box.python_env),
        ("PYTHON_BASE", box.python_base),
        ("PACKAGE", box.package),
        ("HUB", box.hub),
        ("STATE_DB", box.state_db),
        ("RELAY_DIR", box.relay_dir),
        ("CONFIG", box.config_file),
        ("SECRETS", box.secrets_dir),
    ]
    for prefix, paths in (
        ("REPO", box.repos),
        ("RUNTIME", box.runtime_dirs),
        ("VERSION", box.version_files),
    ):
        params += [(f"{prefix}_{i}", path) for i, path in enumerate(paths)]
    for name, optional in (
        ("CLT", box.clt),
        ("CLAUDE", box.claude),
        ("CLAUDE_REAL", box.claude_real),
        ("TMUX", box.tmux),
        ("TMUX_REAL", box.tmux_real),
        ("TMUX_PREFIX", box.tmux_prefix),
    ):
        if optional is not None:
            params.append((name, optional))
    checked: list[tuple[str, Path]] = []
    for name, path in params:
        if not isinstance(path, Path) or not path.is_absolute():
            raise SandboxError(f"중계기 샌드박스 경로가 절대 경로가 아닙니다: {name}")
        if any(char in str(path) for char in ('"', "\\", "\n")):
            raise SandboxError(
                f"중계기 샌드박스 경로에 쓸 수 없는 문자가 있습니다: {name}"
            )
        checked.append((name, path))
    return checked


def relay_profile(box: RelaySandbox) -> str:
    """Return the relay profile text for box; every path is a parameter."""
    names = {name for name, _ in _relay_params(box)}
    lines = [
        "(version 1)",
        "(deny default)",
        '(import "system.sb")',
        "",
        "(allow process-fork)",
        "(allow signal (target self))",
        "(allow sysctl-read)",
        "(allow file-read-metadata)",
        "",
        "(allow file-read*",
        '  (subpath (param "PYTHON_BASE"))',
        '  (subpath (param "PYTHON_ENV"))',
        '  (subpath (param "PACKAGE"))',
        '  (literal (string-append (param "HUB") "/targets.toml"))',
        '  (literal (string-append (param "HUB") "/config/pins.toml"))',
        '  (literal (param "HUB"))',
        '  (subpath (string-append (param "HUB") "/.git"))',
        '  (literal (param "STATE_DB"))',
        '  (literal (string-append (param "STATE_DB") "-wal"))',
        '  (literal (string-append (param "STATE_DB") "-shm"))',
        '  (literal "/dev/urandom")',
        '  (literal "/dev/random")',
        '  (literal "/dev/null"))',
    ]
    for i in range(len(box.repos)):
        repo = f'(param "REPO_{i}")'
        lines.append(
            f"(allow file-read* (literal {repo})"
            f' (subpath (string-append {repo} "/.git")))'
        )
    for i in range(len(box.runtime_dirs)):
        runtime = f'(param "RUNTIME_{i}")'
        lines.append("(allow file-read*")
        lines += [
            f'  (subpath (string-append {runtime} "/{sub}"))'
            for sub in ("tasks", "results", "reviews")
        ]
        lines[-1] += ")"
    for i in range(len(box.version_files)):
        lines.append(f'(allow file-read* (literal (param "VERSION_{i}")))')
    lines += [
        "",
        '(allow file-write* (literal "/dev/null"))',
        '(allow file-read* file-write* (subpath (param "RELAY_DIR")))',
        "(allow network-bind (local unix-socket (path-literal"
        f' (string-append (param "RELAY_DIR") "/{RELAY_SOCKET_NAME}"))))',
        "(allow system-socket)",
        "",
        "(allow process-exec",
        '  (literal (param "PYTHON_EXE"))',
        '  (literal (param "PYTHON_REAL"))',
        '  (literal (string-append (param "PYTHON_BASE")'
        ' "/Resources/Python.app/Contents/MacOS/Python"))',
        '  (literal "/usr/bin/sw_vers"))',
        '(allow file-read* (literal "/usr/bin/sw_vers"))',
    ]
    if "CLT" in names:
        lines += [
            '(allow file-read* (subpath (param "CLT")))',
            "(allow process-exec"
            ' (literal (string-append (param "CLT") "/usr/bin/git")))',
        ]
    if "CLAUDE" in names:
        lines += [
            "(allow process-exec"
            ' (literal (param "CLAUDE")) (literal (param "CLAUDE_REAL")))',
            "(allow file-read*"
            ' (literal (param "CLAUDE")) (literal (param "CLAUDE_REAL")))',
        ]
    if "TMUX" in names:
        lines += [
            "(allow process-exec"
            ' (literal (param "TMUX")) (literal (param "TMUX_REAL")))',
            '(allow file-read* (subpath (param "TMUX_PREFIX")))',
        ]
    # SBPL lets a later rule win over an earlier one, so the deny comes last.
    lines += [
        "",
        "(deny file-read* file-read-metadata file-write*",
        '  (literal (param "CONFIG"))',
        '  (subpath (param "SECRETS")))',
    ]
    return "\n".join(lines) + "\n"


def wrap_relay(argv: Sequence[str], box: RelaySandbox, *, executable: str) -> list[str]:
    """Return argv run under the relay profile with box as its parameters."""
    params = _relay_params(box)
    wrapped = [executable, "-p", relay_profile(box)]
    for name, path in params:
        wrapped += ["-D", f"{name}={path}"]
    return [*wrapped, *argv]


def _clt(run: Callable[..., subprocess.CompletedProcess[str]]) -> Path | None:
    """Return the resolved Command Line Tools path, or None if it is not found."""
    try:
        result = run([XCODE_SELECT, "-p"], capture_output=True, text=True, timeout=10)
    except OSError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    text = (result.stdout or "").strip()
    if not text or not Path(text).is_absolute():
        return None
    return Path(text).resolve()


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
    claude_real: Path | None = None
    if claude is not None:
        if not claude.is_absolute():
            raise SandboxError("claude의 경로가 절대 경로가 아닙니다")
        claude_real = Path(os.path.realpath(claude))
    found = shutil.which("tmux") if tmux is None else tmux
    tmux_path: Path | None = None
    tmux_real: Path | None = None
    tmux_prefix: Path | None = None
    if found:
        tmux_path = Path(found)
        if not tmux_path.is_absolute():
            raise SandboxError("tmux의 절대 경로를 찾지 못했습니다")
        tmux_prefix = tmux_path.parent.parent.resolve()
        private = [rota_home.resolve(), Path.home().resolve()]
        if tmux_prefix == Path("/") or any(
            tmux_prefix == path or tmux_prefix in path.parents for path in private
        ):
            raise SandboxError("tmux 설치 접두사가 너무 넓습니다")
        tmux_real = Path(os.path.realpath(tmux_path))
    names = sorted(targets)
    return RelaySandbox(
        python_exe=Path(sys.executable),
        python_real=Path(os.path.realpath(sys.executable)),
        python_env=Path(sys.prefix).resolve(),
        python_base=Path(sys.base_prefix).resolve(),
        package=Path(rota.__file__).resolve().parent.parent,
        hub=hub.resolve(),
        repos=tuple(targets[name].resolve() for name in names),
        runtime_dirs=tuple((rota_home / name).resolve() for name in names),
        state_db=state_db.resolve(),
        version_files=tuple(path.resolve() for path in version_files),
        relay_dir=relay_dir.resolve(),
        config_file=config_file.resolve(),
        secrets_dir=(rota_home / "secrets").resolve(),
        clt=_clt(run),
        claude=claude,
        claude_real=claude_real,
        tmux=tmux_path,
        tmux_real=tmux_real,
        tmux_prefix=tmux_prefix,
    )


# Codex runs (ADR 0028)

CODEX_TLS_SERVICES = (
    "com.apple.trustd.agent",
    "com.apple.trustd",
    "com.apple.SecurityServer",
    "com.apple.securityd",
    "com.apple.securityd.xpc",
)
CODEX_WRITE_DIRS = (
    "sessions",
    "tmp",
    "cache",
    "thread-writer-locks",
    "shell_snapshots",
    "skills",
)
CODEX_WRITE_FILES = ("models_cache.json", ".sqlite-maintenance.lock", "installation_id")
CODEX_DENY_FILES = ("config.toml", "auth.json", "hooks.json")
CODEX_SQLITE_PATTERN = r"[a-z_]+_[0-9]+\.sqlite(-wal|-shm)?"


def codex_profile(*, port: int, codex_home: Path, output: Path | None = None) -> str:
    """The gate profile adapted for one Codex run (ADR 0028).

    output None: an implementation run, which writes the worktree.
    output set: a review or explore run, which writes only that file.
    """
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be an integer between 1 and 65535")

    codex_home = codex_home.resolve()
    output = output.resolve() if output is not None else None
    for path in (codex_home, output):
        if path is not None and any(
            char in '"\\' or ord(char) < 0x20 or ord(char) == 0x7F for char in str(path)
        ):
            raise ValueError(
                "profile paths must not contain quotes, backslashes or controls"
            )
    if output is not None and output.is_dir():
        raise ValueError("output must not be a directory")

    ch = str(codex_home)
    profile = PROFILE.replace(
        '  (subpath (string-append (param "HOME") "/.codex"))\n', "", 1
    )
    profile = profile.replace(
        "(deny network*)",
        f'(deny network*)\n(allow network-outbound (remote ip "localhost:{port}"))',
        1,
    )
    if output is not None:
        profile = profile.replace('  (subpath (param "WORKTREE"))\n', "", 1)

    lines = [f'  (regex #"^{re.escape(ch)}/{CODEX_SQLITE_PATTERN}$")\n']
    lines.extend(f'  (subpath "{ch}/{name}")\n' for name in CODEX_WRITE_DIRS)
    lines.extend(f'  (literal "{ch}/{name}")\n' for name in CODEX_WRITE_FILES)
    if output is not None:
        lines.append(f'  (literal "{output}")\n')
    tmpdir_allow = '  (subpath (param "TMPDIR"))\n'
    profile = profile.replace(tmpdir_allow, tmpdir_allow + "".join(lines), 1)

    denies = " ".join(f'(literal "{ch}/{name}")' for name in CODEX_DENY_FILES)
    names = " ".join(f'(global-name "{name}")' for name in CODEX_TLS_SERVICES)
    tail = (
        f"\n(deny file-write* {denies})\n"
        f"(allow mach-lookup {names})\n"
        '(allow file-read* (subpath "/Library/Keychains"))\n'
    )
    return profile + tail


def wrap_codex(
    argv: Sequence[str],
    *,
    executable: str,
    worktree: Path,
    tmpdir: Path,
    home: Path,
    codex_home: Path,
    port: int,
    output: Path | None = None,
) -> list[str]:
    """Return argv run under codex_profile with the parameters that wrap passes."""
    return [
        executable,
        "-p",
        codex_profile(port=port, codex_home=codex_home, output=output),
        "-D",
        f"WORKTREE={worktree.resolve()}",
        "-D",
        f"TMPDIR={tmpdir.resolve()}",
        "-D",
        f"HOME={home.resolve()}",
        *argv,
    ]
