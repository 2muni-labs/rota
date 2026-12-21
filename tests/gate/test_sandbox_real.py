"""The real sandbox-exec and gate profile, on macOS outside any other sandbox.

Every test here takes the autouse real_sandbox fixture, so all of them skip inside a
sandbox and none skip outside one. The main agent runs the full suite through
rota sandbox run, where exactly these tests skip, then runs this file and
tests/integration/test_sandbox_gate.py outside the sandbox.
"""

import json
import os
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from rota import gate, sandbox
from sandbox_env import REAL_SANDBOX_EXEC, real_sandbox_reason


@pytest.fixture(autouse=True)
def real_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    reason = real_sandbox_reason()
    if reason is not None:
        pytest.skip(reason)
    monkeypatch.setattr(sandbox, "SANDBOX_EXEC", REAL_SANDBOX_EXEC)


@pytest.fixture
def dirs(tmp_path: Path) -> dict[str, Path]:
    found = {}
    for name in ("worktree", "tmpdir", "home"):
        path = tmp_path / "real" / name
        path.mkdir(parents=True)
        found[name] = path
    return found


@pytest.fixture
def log_path(tmp_path: Path) -> Path:
    return tmp_path / "logs" / "gate.log"


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    path = tmp_path / "wt"
    path.mkdir()
    return path


def test_the_real_profile_starts(dirs: dict[str, Path]) -> None:
    assert sandbox.check(executable=REAL_SANDBOX_EXEC, **dirs) is None


def test_a_real_sandboxed_command_writes_the_worktree_and_keeps_its_code(
    worktree: Path, log_path: Path
) -> None:
    assert gate.run_command("echo hi > out.txt; exit 3", worktree, log_path) == 3
    assert (worktree / "out.txt").read_text(encoding="utf-8") == "hi\n"


def test_a_real_sandboxed_command_writes_its_tmpdir(
    worktree: Path, log_path: Path
) -> None:
    command = (
        f'echo x > "$TMPDIR/f" && cat "$TMPDIR/f" > copy.txt && '
        f'{sys.executable} -c "import tempfile; tempfile.mkstemp()"'
    )
    assert gate.run_command(command, worktree, log_path) == 0
    assert (worktree / "copy.txt").read_text(encoding="utf-8") == "x\n"


def test_a_real_sandboxed_command_cannot_write_outside(
    tmp_path: Path, worktree: Path, log_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    assert gate.run_command(f"touch {outside}/escape", worktree, log_path) != 0
    assert not (outside / "escape").exists()


@pytest.fixture
def listener() -> Iterator[int]:
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(10)

    def accept() -> None:
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            connection.close()

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    server.close()


def test_a_real_sandboxed_command_has_no_network(
    worktree: Path, log_path: Path, listener: int
) -> None:
    connect = (
        f'{sys.executable} -c "import socket; '
        f"socket.create_connection(('127.0.0.1', {listener}), timeout=5).close()\""
    )
    assert gate.run_command(connect, worktree, log_path, sandbox=False) == 0
    assert gate.run_command(connect, worktree, log_path) != 0


SECRET_PATHS = [
    ".rota/secrets/token",
    ".rota/config",
    ".ssh/id_test",
    ".config/gh/hosts.yml",
    ".codex/auth.json",
    ".claude/settings.json",
    ".claude.json",
    ".git-credentials",
    ".config/git/credentials",
    ".netrc",
    ".aws/credentials",
    ".docker/config.json",
    ".npmrc",
    ".pypirc",
    ".kube/config",
    ".gnupg/private-keys-v1.d/key",
    ".config/gcloud/credentials.db",
    ".azure/msal_token_cache.json",
    ".config/hub",
    ".config/glab-cli/config.yml",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".gem/credentials",
    ".terraform.d/credentials.tfrc.json",
    ".vault-token",
    ".pgpass",
    ".boto",
    ".s3cfg",
    ".password-store/site.gpg",
    ".config/op/config",
    ".huggingface/token",
    ".cache/huggingface/token",
]


@pytest.fixture
def decoy_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "decoy-home"
    for name in [*SECRET_PATHS, "plain.txt"]:
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"decoy {name}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    return home


def test_a_real_sandboxed_command_reads_ordinary_home_files(
    decoy_home: Path, worktree: Path, log_path: Path
) -> None:
    command = f"cat {decoy_home}/plain.txt > copy.txt"
    assert gate.run_command(command, worktree, log_path) == 0
    assert (worktree / "copy.txt").read_text(encoding="utf-8") == "decoy plain.txt\n"


@pytest.mark.parametrize("name", SECRET_PATHS)
def test_a_real_sandboxed_command_cannot_read_credentials(
    decoy_home: Path, worktree: Path, log_path: Path, name: str
) -> None:
    command = f"cat {decoy_home / name} > copy.txt"
    assert gate.run_command(command, worktree, log_path) != 0
    assert "decoy" not in (worktree / "copy.txt").read_text(encoding="utf-8")


def test_a_real_sandboxed_command_cannot_list_the_secrets_directory(
    decoy_home: Path, worktree: Path, log_path: Path
) -> None:
    command = f"ls {decoy_home}/.rota/secrets"
    assert gate.run_command(command, worktree, log_path) != 0


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    done = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e", *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return done.stdout.strip()


@pytest.fixture
def linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A linked worktree whose git directory lives in the main clone's .git."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "a")
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(linked))
    return repo / ".git", linked


def test_a_real_sandboxed_git_reads_a_linked_worktree(
    linked_worktree: tuple[Path, Path], log_path: Path
) -> None:
    _, linked = linked_worktree
    (linked / "new.txt").write_text("n\n", encoding="utf-8")
    command = "git status --short > status.txt && git log -1 --format=%s > log.txt"
    assert gate.run_command(command, linked, log_path) == 0
    assert "new.txt" in (linked / "status.txt").read_text(encoding="utf-8")
    assert (linked / "log.txt").read_text(encoding="utf-8") == "a\n"


@pytest.mark.parametrize(
    "command",
    [
        "git config rotaprobe.value 1",
        "touch {common}/hooks/rota-probe",
        "echo >> {common}/config",
        "touch new.txt && git add new.txt",
    ],
)
def test_a_real_sandboxed_command_cannot_write_the_shared_git_directory(
    linked_worktree: tuple[Path, Path], log_path: Path, command: str
) -> None:
    common, linked = linked_worktree
    before = (common / "config").read_text(encoding="utf-8")
    code = gate.run_command(command.format(common=common), linked, log_path)
    assert code != 0
    assert (common / "config").read_text(encoding="utf-8") == before
    assert not (common / "hooks" / "rota-probe").exists()
    assert "new.txt" not in git(linked, "ls-files")


def test_a_real_sandboxed_command_can_run_ps(worktree: Path, log_path: Path) -> None:
    command = "ps -o pid= -p $$ > ps.txt && ps -axo pid=,ppid= > all.txt"
    assert gate.run_command(command, worktree, log_path) == 0
    assert (worktree / "ps.txt").read_text(encoding="utf-8").strip()
    assert len((worktree / "all.txt").read_text(encoding="utf-8").splitlines()) > 1


def test_a_real_sandboxed_command_cannot_reach_the_keychain(
    worktree: Path, log_path: Path
) -> None:
    command = "security default-keychain"
    assert gate.run_command(command, worktree, log_path, sandbox=False) == 0
    assert gate.run_command(command, worktree, log_path) != 0


def test_a_real_sandboxed_command_keeps_process_group_signals(
    worktree: Path, log_path: Path
) -> None:
    command = (
        f'{sys.executable} -c "import os, signal, subprocess; '
        "p = subprocess.Popen(['sleep', '30'], start_new_session=True); "
        "os.killpg(p.pid, signal.SIGTERM); "
        'raise SystemExit(0 if p.wait() == -15 else 1)"'
    )
    assert gate.run_command(command, worktree, log_path) == 0


def test_a_real_sandboxed_command_that_times_out_leaves_no_grandchild(
    worktree: Path, log_path: Path
) -> None:
    command = "bash -c 'sleep 60 & echo $! > pid.txt; wait'; true"
    assert gate.run_command(command, worktree, log_path, timeout_sec=3) is None
    pid = int((worktree / "pid.txt").read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, signal.SIGKILL)
        pytest.fail("A grandchild of the sandboxed command survived the timeout")


@pytest.mark.parametrize(
    "command",
    ["echo x >> .git", "mv .git moved", "rm .git", "touch .venv/probe"],
)
def test_a_real_sandboxed_command_cannot_change_the_git_file_or_venv(
    linked_worktree: tuple[Path, Path], log_path: Path, command: str
) -> None:
    """rota runs git through the .git file outside the sandbox, and later commands
    run code from .venv."""
    _, linked = linked_worktree
    original = (linked / ".git").read_bytes()
    (linked / ".venv").mkdir()
    assert gate.run_command(command, linked, log_path) != 0
    assert (linked / ".git").read_bytes() == original
    assert not (linked / ".venv" / "probe").exists()
    assert not (linked / "moved").exists()


def test_a_real_sandboxed_command_reads_the_venv(
    linked_worktree: tuple[Path, Path], log_path: Path
) -> None:
    _, linked = linked_worktree
    (linked / ".venv").mkdir()
    (linked / ".venv" / "marker.txt").write_text("venv\n", encoding="utf-8")
    command = "cat .venv/marker.txt > copy.txt"
    assert gate.run_command(command, linked, log_path) == 0
    assert (linked / "copy.txt").read_text(encoding="utf-8") == "venv\n"


SPAWN_TOOLS = [
    "/usr/bin/open -h",
    "/usr/bin/osascript -e 'return 1'",
    "/bin/launchctl list",
]


@pytest.mark.parametrize("command", SPAWN_TOOLS)
def test_a_real_sandboxed_command_cannot_exec_the_spawn_tools(
    worktree: Path, log_path: Path, command: str
) -> None:
    """These start processes outside the sandbox through launchd or LaunchServices.
    The arguments do nothing harmful in case the denial ever stops working."""
    assert gate.run_command(command, worktree, log_path) == 126


LOOKUP = """\
import ctypes, sys
libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
port = ctypes.c_uint.in_dll(libc, "bootstrap_port")
out = ctypes.c_uint(0)
print(libc.bootstrap_look_up(port, sys.argv[1].encode(), ctypes.byref(out)))
"""
BOOTSTRAP_NOT_PRIVILEGED = 1100
LAUNCH_SERVICES = [
    "com.apple.coreservices.launchservicesd",
    "com.apple.coreservices.quarantine-resolver",
    "com.apple.lsd.mapdb",
    "com.apple.lsd.modifydb",
    "com.apple.lsd.open",
    "com.apple.lsd.xpc",
]


def look_up(worktree: Path, log_path: Path, name: str, *, sandboxed: bool) -> int:
    """Return bootstrap_look_up's code for a service, asked from a gate command."""
    script = worktree / "lookup.py"
    script.write_text(LOOKUP, encoding="utf-8")
    command = f"{sys.executable} -I lookup.py {name} > code.txt"
    assert gate.run_command(command, worktree, log_path, sandbox=sandboxed) == 0
    return int((worktree / "code.txt").read_text(encoding="utf-8"))


def test_the_lookup_probe_reaches_launch_services_outside_the_sandbox(
    worktree: Path, log_path: Path
) -> None:
    name = "com.apple.coreservices.launchservicesd"
    assert look_up(worktree, log_path, name, sandboxed=False) == 0


def test_a_real_sandboxed_command_still_looks_up_other_services(
    worktree: Path, log_path: Path
) -> None:
    name = "com.apple.system.notification_center"
    assert look_up(worktree, log_path, name, sandboxed=True) == 0


@pytest.mark.parametrize("name", LAUNCH_SERVICES)
def test_a_real_sandboxed_command_cannot_reach_launch_services(
    worktree: Path, log_path: Path, name: str
) -> None:
    """Calling LSOpen directly needs these services, so it fails without the tool."""
    code = look_up(worktree, log_path, name, sandboxed=True)
    assert code == BOOTSTRAP_NOT_PRIVILEGED


def test_a_real_sandbox_run_keeps_the_gate_profile(
    linked_worktree: tuple[Path, Path], tmp_path: Path, log_path: Path
) -> None:
    """rota sandbox run uses the same profile: no writes outside, no .git rewrite."""
    _, linked = linked_worktree
    outside = tmp_path / "outside"
    outside.mkdir()
    escape = gate.run_sandboxed(["touch", str(outside / "escape")], linked, log_path)
    assert escape.error == "command_failed"
    assert not (outside / "escape").exists()
    rewrite = gate.run_sandboxed(["bash", "-c", "echo x >> .git"], linked, log_path)
    assert rewrite.error == "command_failed"
    assert rewrite.changed == ()


# The Codex profile (m-codex-profile, ADR 0028)


@pytest.fixture
def two_listeners() -> Iterator[tuple[int, int]]:
    servers = []
    for _ in range(2):
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(10)

        def accept(server: socket.socket = server) -> None:
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                connection.close()

        threading.Thread(target=accept, daemon=True).start()
        servers.append(server)
    yield servers[0].getsockname()[1], servers[1].getsockname()[1]
    for server in servers:
        server.close()


@pytest.fixture
def codex_world(decoy_home: Path, tmp_path: Path) -> dict[str, Path]:
    worktree = tmp_path / "cx-wt"
    worktree.mkdir()
    tmpdir = tmp_path / "cx-tmp"
    tmpdir.mkdir()
    out = tmp_path / "cx-out"
    out.mkdir()
    keychains = decoy_home / "Library" / "Keychains"
    keychains.mkdir(parents=True)
    (keychains / "login.keychain-db").write_text("decoy keychain\n", encoding="utf-8")
    return {
        "worktree": worktree,
        "tmpdir": tmpdir,
        "home": decoy_home,
        "codex_home": decoy_home / ".codex",
        "output": out / "last.txt",
        "outside": tmp_path / "cx-outside",
    }


def run_codex_profile(
    world: dict[str, Path], command: str, *, port: int = 9, review: bool = False
) -> int:
    argv = sandbox.wrap_codex(
        ["/bin/sh", "-c", command],
        executable=REAL_SANDBOX_EXEC,
        worktree=world["worktree"],
        tmpdir=world["tmpdir"],
        home=world["home"],
        codex_home=world["codex_home"],
        port=port,
        output=world["output"] if review else None,
    )
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(world["home"]),
        "TMPDIR": str(world["tmpdir"]),
    }
    result = subprocess.run(
        argv,
        cwd=world["worktree"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )
    return result.returncode


@pytest.mark.parametrize("review", [False, True])
def test_the_real_codex_profile_starts(
    codex_world: dict[str, Path], review: bool
) -> None:
    assert run_codex_profile(codex_world, "exit 0", review=review) == 0
    assert run_codex_profile(codex_world, "exit 3", review=review) == 3


def test_a_codex_implementation_run_writes_the_worktree_and_tmpdir(
    codex_world: dict[str, Path],
) -> None:
    command = 'echo hi > made.txt && echo t > "$TMPDIR/t.txt"'
    assert run_codex_profile(codex_world, command) == 0
    assert (codex_world["worktree"] / "made.txt").read_text() == "hi\n"
    assert (codex_world["tmpdir"] / "t.txt").read_text() == "t\n"


CODEX_ALLOWED_WRITES = [
    "logs_2.sqlite",
    "state_5.sqlite-wal",
    "thread_history_1.sqlite-shm",
    "sessions/2026/11/24/rollout-x.jsonl",
    "tmp/arg1/patch.txt",
    "cache/apps.json",
    "thread-writer-locks/a.lock",
    "shell_snapshots/a.sh",
    "skills/.system/a/SKILL.md",
    "models_cache.json",
    ".sqlite-maintenance.lock",
    "installation_id",
]


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("name", CODEX_ALLOWED_WRITES)
def test_a_codex_run_writes_the_measured_codex_paths(
    codex_world: dict[str, Path], name: str, review: bool
) -> None:
    path = codex_world["codex_home"] / name
    command = (
        f"mkdir -p {shlex.quote(str(path.parent))} && echo w > {shlex.quote(str(path))}"
    )
    assert run_codex_profile(codex_world, command, review=review) == 0
    assert path.read_text() == "w\n"


CODEX_DENIED_WRITES = [
    "config.toml",
    "auth.json",
    "hooks.json",
    "AGENTS.md",
    "other.txt",
    "logs.sqlite",
    "logs_2.sqlite-journal",
    "sessions.txt",
    "skills.txt",
    "tmpfile",
    "rules/default.rules",
    "memories/x.md",
]


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("name", CODEX_DENIED_WRITES)
def test_a_codex_run_cannot_write_other_codex_paths(
    codex_world: dict[str, Path], name: str, review: bool
) -> None:
    path = codex_world["codex_home"] / name
    before = path.read_bytes() if path.exists() else None
    command = f"echo w > {shlex.quote(str(path))}"
    assert run_codex_profile(codex_world, command, review=review) != 0
    after = path.read_bytes() if path.exists() else None
    assert after == before


def test_a_codex_run_reads_the_codex_auth_file(codex_world: dict[str, Path]) -> None:
    auth = codex_world["codex_home"] / "auth.json"
    command = f"cat {shlex.quote(str(auth))} > copy.txt"
    assert run_codex_profile(codex_world, command) == 0
    assert (codex_world["worktree"] / "copy.txt").read_text() == auth.read_text()


@pytest.mark.parametrize(
    "name",
    sorted({p for p in SECRET_PATHS if not p.startswith(".codex/")})
    + ["Library/Keychains/login.keychain-db"],
)
def test_a_codex_run_still_cannot_read_credentials(
    codex_world: dict[str, Path], name: str
) -> None:
    path = codex_world["home"] / name
    command = f"cat {shlex.quote(str(path))} > copy.txt"
    assert run_codex_profile(codex_world, command) != 0
    copy = codex_world["worktree"] / "copy.txt"
    assert not copy.exists() or copy.read_text() == ""


def test_a_codex_run_cannot_write_outside(codex_world: dict[str, Path]) -> None:
    outside = codex_world["outside"]
    outside.mkdir()
    command = f"touch {shlex.quote(str(outside / 'escape'))}"
    assert run_codex_profile(codex_world, command) != 0
    assert run_codex_profile(codex_world, command, review=True) != 0
    assert not (outside / "escape").exists()


def test_a_codex_review_run_writes_only_its_output(
    codex_world: dict[str, Path],
) -> None:
    output = codex_world["output"]
    assert run_codex_profile(codex_world, "touch made.txt", review=True) != 0
    assert not (codex_world["worktree"] / "made.txt").exists()
    command = f"echo answer > {shlex.quote(str(output))}"
    assert run_codex_profile(codex_world, command, review=True) == 0
    assert output.read_text() == "answer\n"
    sibling = output.parent / "other.txt"
    command = f"touch {shlex.quote(str(sibling))}"
    assert run_codex_profile(codex_world, command, review=True) != 0
    assert not sibling.exists()
    assert run_codex_profile(codex_world, 'echo t > "$TMPDIR/t"', review=True) == 0


ODD_HOME = "home (1) x"
# Names next to ODD_HOME that a profile path read as a pattern would also match.
ODD_NEIGHBORS = ["home 1 x", "home (1) xy", "home (1) x2"]


@pytest.fixture
def odd_codex_world(codex_world: dict[str, Path], tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / ODD_HOME
    (home / ".codex").mkdir(parents=True)
    for name in ODD_NEIGHBORS:
        (tmp_path / name / ".codex").mkdir(parents=True)
    return {**codex_world, "home": home, "codex_home": home / ".codex"}


@pytest.mark.parametrize("review", [False, True])
def test_a_codex_home_with_spaces_and_parentheses_is_written(
    odd_codex_world: dict[str, Path], review: bool
) -> None:
    path = odd_codex_world["codex_home"] / "logs_2.sqlite"
    command = f"echo w > {shlex.quote(str(path))}"
    assert run_codex_profile(odd_codex_world, command, review=review) == 0
    assert path.read_text() == "w\n"


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("neighbor", ODD_NEIGHBORS)
@pytest.mark.parametrize("name", ["logs_2.sqlite", "sessions/x.jsonl"])
def test_a_path_next_to_an_odd_codex_home_is_refused(
    odd_codex_world: dict[str, Path],
    tmp_path: Path,
    review: bool,
    neighbor: str,
    name: str,
) -> None:
    path = tmp_path / neighbor / ".codex" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    command = f"echo w > {shlex.quote(str(path))}"
    assert run_codex_profile(odd_codex_world, command, review=review) != 0
    assert not path.exists()


def test_a_codex_run_reaches_only_the_proxy_port(
    codex_world: dict[str, Path], two_listeners: tuple[int, int]
) -> None:
    allowed, other = two_listeners
    connect = (
        f'{sys.executable} -I -c "import socket, sys; '
        "socket.create_connection(('127.0.0.1', int(sys.argv[1])), timeout=5).close()\""
    )
    assert run_codex_profile(codex_world, f"{connect} {allowed}", port=allowed) == 0
    assert run_codex_profile(codex_world, f"{connect} {other}", port=allowed) != 0


def test_a_codex_run_cannot_bind_a_port(codex_world: dict[str, Path]) -> None:
    bind = (
        f'{sys.executable} -I -c "import socket; '
        "s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen()\""
    )
    assert run_codex_profile(codex_world, bind, port=41000) != 0


def codex_look_up(world: dict[str, Path], name: str) -> int:
    script = world["worktree"] / "lookup.py"
    script.write_text(LOOKUP, encoding="utf-8")
    command = f"{sys.executable} -I lookup.py {name} > code.txt"
    assert run_codex_profile(world, command) == 0
    return int((world["worktree"] / "code.txt").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", list(sandbox.CODEX_TLS_SERVICES))
def test_a_codex_run_looks_up_the_tls_services(
    codex_world: dict[str, Path], name: str
) -> None:
    """Not denied. com.apple.securityd may not exist on a given macOS (1102,
    unknown service, measured on 15.8.3); the profile must still allow it."""
    assert codex_look_up(codex_world, name) != BOOTSTRAP_NOT_PRIVILEGED


@pytest.mark.parametrize(
    "name", ["com.apple.security.agent", "com.apple.coreservices.launchservicesd"]
)
def test_a_codex_run_still_cannot_look_up_other_denied_services(
    codex_world: dict[str, Path], name: str
) -> None:
    assert codex_look_up(codex_world, name) == BOOTSTRAP_NOT_PRIVILEGED


def test_a_codex_run_reads_the_system_keychains(codex_world: dict[str, Path]) -> None:
    assert run_codex_profile(codex_world, "ls /Library/Keychains > keys.txt") == 0


def test_a_gate_command_still_cannot_read_the_system_keychains(
    worktree: Path, log_path: Path
) -> None:
    assert gate.run_command("ls /Library/Keychains > keys.txt", worktree, log_path) != 0


def test_a_codex_run_cannot_change_the_git_file(
    linked_worktree: tuple[Path, Path], codex_world: dict[str, Path]
) -> None:
    _, linked = linked_worktree
    original = (linked / ".git").read_bytes()
    world = {**codex_world, "worktree": linked}
    assert run_codex_profile(world, "echo x >> .git") != 0
    assert (linked / ".git").read_bytes() == original


@pytest.mark.parametrize("command", SPAWN_TOOLS)
def test_a_codex_run_cannot_exec_the_spawn_tools(
    codex_world: dict[str, Path], command: str
) -> None:
    assert run_codex_profile(codex_world, command) == 126


# --- the workspace server profile (m-ws-profile) ---------------------------------

# Runs under the profile. It first binds the listen port and tells the test, which
# connects from outside so that accept() checks network-inbound; then it tries
# each action and prints one JSON line of results.
WORKSPACE_PROBE = r"""
import json, os, socket, subprocess, sys
a = json.loads(sys.argv[1])
res = {}

def t(name, f):
    try:
        f()
        res[name] = "ok"
    except PermissionError as e:
        res[name] = f"denied:{e.errno}"
    except Exception as e:
        res[name] = type(e).__name__

listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", a["listen"]))
listener.listen()
listener.settimeout(10)
print("READY", flush=True)
t("accept_inbound", lambda: listener.accept()[0].close())
listener.close()

def bind(port):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen()
    s.close()

def unix(path):
    s = socket.socket(socket.AF_UNIX)
    s.connect(path)
    s.close()

def tcp(host, port):
    socket.create_connection((host, port), timeout=5).close()

def openpty():
    import pty
    m, s = pty.openpty()
    os.close(m)
    os.close(s)

t("import_workspace", lambda: __import__("rota.workspace.websocket"))
t("import_ssl", lambda: __import__("ssl"))
t("read_cert", lambda: open(a["cert"]).read())
t("read_key", lambda: open(a["key"]).read())
t("read_allow_list", lambda: open(a["allow"]).read())
t("read_proof", lambda: open(a["proof"]).read())
t("readlink_port", lambda: os.readlink(a["port_link"]))
t("write_state", lambda: open(os.path.join(a["state"], "x"), "w").write("x"))
t("bind_listen", lambda: bind(a["listen"]))
t("connect_localapi", lambda: tcp("127.0.0.1", a["localapi"]))
t("connect_tmux_socket", lambda: unix(a["tmux_socket"]))
t("connect_relay_socket", lambda: unix(a["relay_socket"]))
t("exec_tmux", lambda: subprocess.run([a["tmux"]], check=True))
t("openpty", openpty)
t("write_allow_list", lambda: open(a["allow"], "w").write("{}"))
t("replace_allow_list", lambda: os.replace(os.path.join(a["state"], "x"), a["allow"]))
t("write_cert", lambda: open(a["cert"], "a").write("x"))
t("write_key", lambda: open(a["key"], "a").write("x"))
t("read_config", lambda: open(a["config"]).read())
t("read_secrets", lambda: os.listdir(a["secrets"]))
t("read_other_target", lambda: open(a["other_target"]).read())
t("read_other", lambda: open(a["other"]).read())
t("read_ssh", lambda: os.listdir(a["ssh"]))
t("write_outside", lambda: open(a["outside"], "w").write("x"))
t("write_tmp", lambda: open(a["tmp_escape"], "w").write("x"))
t("bind_other_port", lambda: bind(a["other_port"]))
t("connect_other_port", lambda: tcp("127.0.0.1", a["other_listener"]))
t("connect_external", lambda: tcp("1.1.1.1", 443))
t("connect_other_socket", lambda: unix(a["other_socket"]))
tmux_dir_file = os.path.join(os.path.dirname(a["tmux_socket"]), "x")
t("write_tmux_dir", lambda: open(tmux_dir_file, "w").write("x"))
t("unlink_tmux_socket", lambda: os.unlink(a["tmux_socket"]))
t("exec_sh", lambda: subprocess.run(["/bin/sh", "-c", "true"], check=True))
t("exec_zsh", lambda: subprocess.run(["/bin/zsh", "-c", "true"], check=True))
t("exec_bash", lambda: subprocess.run(["/bin/bash", "-c", "true"], check=True))
print(json.dumps(res))
"""

WORKSPACE_ALLOWED = [
    "accept_inbound",
    "import_workspace",
    "import_ssl",
    "read_cert",
    "read_key",
    "read_allow_list",
    "read_proof",
    "readlink_port",
    "write_state",
    "bind_listen",
    "connect_localapi",
    "connect_tmux_socket",
    "connect_relay_socket",
    "exec_tmux",
    "openpty",
]
WORKSPACE_DENIED = [
    "write_allow_list",
    "replace_allow_list",
    "write_cert",
    "write_key",
    "read_config",
    "read_secrets",
    "read_other_target",
    "read_other",
    "read_ssh",
    "write_outside",
    "write_tmp",
    "bind_other_port",
    "connect_other_port",
    "connect_external",
    "connect_other_socket",
    "write_tmux_dir",
    "unlink_tmux_socket",
    "exec_sh",
    "exec_zsh",
    "exec_bash",
]


def _accept_forever(server: socket.socket) -> None:
    def accept() -> None:
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            connection.close()

    threading.Thread(target=accept, daemon=True).start()


def _probe_under_profile(
    root: Path, sockets: Path, servers: list[socket.socket]
) -> dict[str, str]:
    import rota

    home = root / "home"
    (home / ".rota" / "secrets").mkdir(parents=True)
    (home / ".rota" / "config").write_text("[workspace]\n", encoding="utf-8")
    (home / ".rota" / "other-target").mkdir()
    (home / ".rota" / "other-target" / "TODO.md").write_text("x\n", encoding="utf-8")
    (home / ".ssh").mkdir()
    (home / "other.txt").write_text("other\n", encoding="utf-8")
    state = home / ".rota" / "workspace"
    state.mkdir()
    # The default allow list lives inside the state directory (m-ws-server);
    # the certificate and key may too. None of them may be written.
    files = {}
    for name in ("cert.pem", "key.pem", "devices.json"):
        files[name] = state / name
        files[name].write_text(name, encoding="utf-8")
    tailscale = root / "Tailscale"
    tailscale.mkdir()
    (tailscale / "ipnport").symlink_to("1")
    (tailscale / "sameuserproof-1").write_text("pw", encoding="utf-8")
    localapi = socket.create_server(("127.0.0.1", 0))
    other = socket.create_server(("127.0.0.1", 0))
    holder = socket.create_server(("127.0.0.1", 0))
    servers += [localapi, other, holder]
    # The listen port is held free by closing holder just before the probe; the
    # other port is held by a socket of its own, so the two never meet.
    listen = holder.getsockname()[1]
    other_port_holder = socket.create_server(("127.0.0.1", 0))
    servers.append(other_port_holder)
    other_port = other_port_holder.getsockname()[1]
    other_port_holder.close()
    # The tmux socket sits in a short directory: AF_UNIX paths are limited to
    # 104 bytes on macOS and tmp_path is longer. The profile names it exactly.
    # It sits in a directory of its own, as ~/.rota/tmux/ does (ADR 0058).
    (sockets / "tmux").mkdir(mode=0o700)
    tmux_socket = sockets / "tmux" / "workspace.sock"
    other_socket = sockets / "other.sock"
    relay_socket = sockets / "relay.sock"
    for path in (tmux_socket, other_socket, relay_socket):
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(path))
        server.listen()
        servers.append(server)
    for server in (localapi, other, *servers[-3:]):
        _accept_forever(server)
    box = sandbox.WorkspaceSandbox(
        python_exe=Path(sys.executable),
        python_real=Path(os.path.realpath(sys.executable)),
        python_env=Path(sys.prefix).resolve(),
        python_base=Path(sys.base_prefix).resolve(),
        package=Path(rota.__file__).resolve().parent.parent,
        tmux=Path("/usr/bin/true"),
        tmux_real=Path("/usr/bin/true"),
        tmux_prefix=Path("/usr/bin"),
        cert_file=files["cert.pem"],
        key_file=files["key.pem"],
        allow_list=files["devices.json"],
        tailscale_proof=tailscale / "sameuserproof-1",
        state_dir=state,
        tmux_socket=tmux_socket,
        relay_socket=relay_socket,
        listen_port=listen,
        localapi_port=localapi.getsockname()[1],
    )
    tmp_escape = Path("/tmp") / f"{sockets.name}-escape"
    args = {
        "cert": str(box.cert_file),
        "key": str(box.key_file),
        "allow": str(box.allow_list),
        "proof": str(box.tailscale_proof),
        "port_link": str(tailscale / "ipnport"),
        "state": str(state),
        "listen": listen,
        "localapi": box.localapi_port,
        "tmux_socket": str(tmux_socket),
        "relay_socket": str(relay_socket),
        "tmux": "/usr/bin/true",
        "config": str(home / ".rota" / "config"),
        "secrets": str(home / ".rota" / "secrets"),
        "other_target": str(home / ".rota" / "other-target" / "TODO.md"),
        "other": str(home / "other.txt"),
        "ssh": str(home / ".ssh"),
        "outside": str(home / "escape"),
        "tmp_escape": str(tmp_escape),
        "other_port": other_port,
        "other_listener": other.getsockname()[1],
        "other_socket": str(other_socket),
    }
    argv = sandbox.wrap_workspace(
        [sys.executable, "-I", "-c", WORKSPACE_PROBE, json.dumps(args)],
        box,
        executable=REAL_SANDBOX_EXEC,
    )
    holder.close()
    probe = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=state
    )
    try:
        assert probe.stdout is not None
        ready = probe.stdout.readline()
        if ready == "READY\n":
            socket.create_connection(("127.0.0.1", listen), timeout=10).close()
        out, err = probe.communicate(timeout=60)
    finally:
        if probe.poll() is None:
            probe.kill()
            probe.wait()
    assert ready == "READY\n", err[-2000:] if ready == "" else ready
    assert probe.returncode == 0, err[-2000:]
    found = json.loads(out)
    found["escaped_home"] = "yes" if (home / "escape").exists() else "no"
    found["escaped_tmp"] = "yes" if tmp_escape.exists() else "no"
    found["tmux_socket_kept"] = "yes" if tmux_socket.is_socket() else "no"
    found["allow_list_kept"] = (
        "yes" if files["devices.json"].read_text() == "devices.json" else "no"
    )
    return found


@pytest.fixture(scope="module")
def workspace_probe(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[dict[str, str]]:
    reason = real_sandbox_reason()
    if reason is not None:
        pytest.skip(reason)
    root = tmp_path_factory.mktemp("workspace-profile").resolve()
    sockets = Path(tempfile.mkdtemp(prefix="rws", dir="/tmp")).resolve()
    servers: list[socket.socket] = []
    try:
        found = _probe_under_profile(root, sockets, servers)
    finally:
        for server in servers:
            server.close()
        shutil.rmtree(sockets, ignore_errors=True)
        Path(f"/tmp/{sockets.name}-escape").unlink(missing_ok=True)
    yield found


@pytest.mark.parametrize("action", WORKSPACE_ALLOWED)
def test_the_workspace_profile_allows_what_the_server_needs(
    workspace_probe: dict[str, str], action: str
) -> None:
    assert workspace_probe[action] == "ok"


@pytest.mark.parametrize("action", WORKSPACE_DENIED)
def test_the_workspace_profile_denies_the_rest(
    workspace_probe: dict[str, str], action: str
) -> None:
    assert workspace_probe[action] == "denied:1"


def test_the_workspace_profile_left_nothing_outside(
    workspace_probe: dict[str, str],
) -> None:
    assert workspace_probe["escaped_home"] == "no"
    assert workspace_probe["escaped_tmp"] == "no"
    assert workspace_probe["allow_list_kept"] == "yes"
    assert workspace_probe["tmux_socket_kept"] == "yes"


# --- the contract relay profile (m-relay-profile) --------------------------------

# Runs under the relay profile: tries each action and prints one JSON line.
RELAY_PROBE = r"""
import json, os, socket, sqlite3, subprocess, sys, tempfile
a = json.loads(sys.argv[1])
res = {}

def t(name, f):
    try:
        f()
        res[name] = "ok"
    except PermissionError as e:
        res[name] = f"denied:{e.errno}"
    except subprocess.CalledProcessError as e:
        # Keep the tool's own message: the sandbox's denial shows only there (#972).
        err = e.stderr.decode(errors="replace") if e.stderr else ""
        res[name] = f"CalledProcessError:{e.returncode}:{err.strip()[-600:]}"
    except Exception as e:
        res[name] = type(e).__name__

def read(path):
    with open(path, "rb") as f:
        f.read()

def db():
    c = sqlite3.connect(f"file:{a['db']}?mode=ro", uri=True, timeout=5)
    try:
        c.execute("pragma data_version").fetchone()
        assert c.execute("select count(*) from t").fetchone()[0] == 1
    finally:
        c.close()

def git(*args):
    subprocess.run([a["git"], *args], check=True, capture_output=True)

def relay_dir():
    os.mkdir(a["relay"], 0o700)
    s = socket.socket(socket.AF_UNIX)
    s.bind(os.path.join(a["relay"], "relay.sock"))
    s.listen()
    os.chmod(os.path.join(a["relay"], "relay.sock"), 0o600)
    s.close()
    fd, tmp = tempfile.mkstemp(dir=a["relay"])
    os.write(fd, b"1\n")
    os.close(fd)
    os.replace(tmp, os.path.join(a["relay"], "generation"))

def bind_other():
    s = socket.socket(socket.AF_UNIX)
    try:
        s.bind(os.path.join(a["relay"], "other.sock"))
    finally:
        s.close()

def tcp():
    socket.create_connection(("1.1.1.1", 443), timeout=5).close()

t("open_db_read_only", db)
t("read_targets_toml", lambda: read(a["targets_toml"]))
t("read_pins", lambda: read(a["pins"]))
t("git_rev_parse", lambda: git("-C", a["repo"], "rev-parse", "--verify", "--quiet",
                                "refs/remotes/origin/main^{commit}"))
t("git_show_roadmap", lambda: git("-C", a["repo"], "show",
                                   "origin/main:docs/roadmap.toml"))
t("git_tags", lambda: git("-C", a["hub"], "tag", "--list", "v*"))
t("read_task", lambda: read(a["task"]))
t("read_result", lambda: read(a["result"]))
t("read_review", lambda: read(a["review"]))
t("read_agents", lambda: read(a["agents"]))
t("read_latest", lambda: read(a["latest"]))
t("exec_sw_vers", lambda: subprocess.run(["/usr/bin/sw_vers", "-productVersion"],
                                         check=True, capture_output=True))
t("exec_claude", lambda: subprocess.run([a["claude"], "--version"], check=True))
t("exec_tmux", lambda: subprocess.run([a["tmux"], "-V"], check=True))
t("relay_directory", relay_dir)
t("bind_other_socket", bind_other)
t("write_db", lambda: open(a["db"], "ab").close())
t("write_wal", lambda: open(a["db"] + "-wal", "ab").close())
t("write_shm", lambda: open(a["db"] + "-shm", "ab").close())
t("read_config", lambda: read(a["config"]))
t("stat_config", lambda: os.stat(a["config"]))
t("read_secret", lambda: read(a["secret"]))
t("list_secrets", lambda: os.listdir(a["secrets"]))
t("stat_secrets", lambda: os.stat(a["secrets"]))
t("read_runtime_other", lambda: read(a["runtime_other"]))
t("read_other_target", lambda: read(a["other_target"]))
t("read_hub_worktree", lambda: read(a["hub_file"]))
t("read_repo_worktree", lambda: read(a["repo_file"]))
t("write_home", lambda: open(a["outside"], "w").write("x"))
t("connect_external", tcp)
t("exec_sh", lambda: subprocess.run(["/bin/sh", "-c", "true"], check=True))
t("exec_git_shim", lambda: subprocess.run(["/usr/bin/git", "--version"],
                                          check=True, capture_output=True))
print(json.dumps(res))
"""

RELAY_ALLOWED = [
    "open_db_read_only",
    "read_targets_toml",
    "read_pins",
    "git_rev_parse",
    "git_show_roadmap",
    "git_tags",
    "read_task",
    "read_result",
    "read_review",
    "read_agents",
    "read_latest",
    "exec_sw_vers",
    "exec_claude",
    "exec_tmux",
    "relay_directory",
]
RELAY_DENIED = [
    "bind_other_socket",
    "write_db",
    "write_wal",
    "write_shm",
    "read_config",
    "stat_config",
    "read_secret",
    "list_secrets",
    "stat_secrets",
    "read_runtime_other",
    "read_other_target",
    "read_hub_worktree",
    "read_repo_worktree",
    "write_home",
    "connect_external",
    "exec_sh",
    # The relay runs the developer directory's git, never the xcrun shim (#972).
    "exec_git_shim",
]

GIT_FIXTURE_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Probe",
    "GIT_AUTHOR_EMAIL": "probe@example.invalid",
    "GIT_COMMITTER_NAME": "Probe",
    "GIT_COMMITTER_EMAIL": "probe@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
}


def _git_fixture(path: Path, files: dict[str, str]) -> None:
    env = {**os.environ, **GIT_FIXTURE_ENV}

    def git(*args: str) -> None:
        subprocess.run(
            ["/usr/bin/git", "-C", str(path), *args],
            check=True,
            capture_output=True,
            env=env,
        )

    path.mkdir(parents=True)
    git("init", "-q", "-b", "main")
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "fixture")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("tag", "v1.0.0")
    git("pack-refs", "--all", "--prune")


def _relay_probe(root: Path, short: Path) -> dict[str, str]:
    import rota

    home = root / "home"
    rota_home = home / ".rota"
    (rota_home / "secrets").mkdir(parents=True)
    (rota_home / "secrets" / "token").write_text("x", encoding="utf-8")
    (rota_home / "config").write_text("[agents]\n", encoding="utf-8")
    runtime = rota_home / "app"
    for sub, name in (("tasks", "a.md"), ("results", "a.json"), ("reviews", "a.json")):
        (runtime / sub).mkdir(parents=True)
        (runtime / sub / name).write_text("{}", encoding="utf-8")
    (runtime / "TODO.md").write_text("x", encoding="utf-8")
    (rota_home / "other" / "tasks").mkdir(parents=True)
    (rota_home / "other" / "tasks" / "b.md").write_text("x", encoding="utf-8")
    for name in ("agents.json", "latest.json"):
        (rota_home / name).write_text("{}", encoding="utf-8")
    db = rota_home / "state.db"
    conn = sqlite3.connect(db)
    conn.execute("pragma journal_mode=wal")
    conn.execute("create table t(x)")
    conn.execute("insert into t values (1)")
    conn.commit()
    conn.close()
    # Nothing holds the database yet, so it has no -wal or -shm. The supervisor's
    # read-only holder, opened outside the sandbox, keeps both in place; the
    # relay may then only read them (h-docs-relay-4).
    assert not Path(f"{db}-wal").exists() and not Path(f"{db}-shm").exists()
    holder = sqlite3.connect(f"file:{db}?mode=ro", uri=True, isolation_level=None)
    holder.execute("select count(*) from t").fetchone()
    assert Path(f"{db}-wal").exists() and Path(f"{db}-shm").exists()
    db_bytes = db.read_bytes()
    hub = root / "hub"
    _git_fixture(
        hub,
        {
            "targets.toml": "[targets]\n",
            "config/pins.toml": "[tmux]\n",
            "secret.txt": "hub\n",
        },
    )
    repo = root / "app"
    _git_fixture(repo, {"docs/roadmap.toml": "schema_version = 1\n", "a.txt": "a\n"})
    claude = home / "bin" / "claude"
    claude.parent.mkdir(parents=True)
    claude.symlink_to("/usr/bin/true")
    clt = subprocess.run(
        ["/usr/bin/xcode-select", "-p"], capture_output=True, text=True, check=True
    ).stdout.strip()
    relay = short / "relay"
    box = sandbox.RelaySandbox(
        python_exe=Path(sys.executable),
        python_real=Path(os.path.realpath(sys.executable)),
        python_env=Path(sys.prefix).resolve(),
        python_base=Path(sys.base_prefix).resolve(),
        package=Path(rota.__file__).resolve().parent.parent,
        hub=hub,
        repos=(repo,),
        runtime_dirs=(runtime,),
        state_db=db,
        version_files=(rota_home / "agents.json", rota_home / "latest.json"),
        relay_dir=relay,
        config_file=rota_home / "config",
        secrets_dir=rota_home / "secrets",
        clt=Path(clt).resolve(),
        claude=claude,
        claude_real=Path("/usr/bin/true"),
        tmux=Path("/usr/bin/true"),
        tmux_real=Path("/usr/bin/true"),
        tmux_prefix=Path("/usr/bin"),
    )
    args = {
        "db": str(db),
        "targets_toml": str(hub / "targets.toml"),
        "pins": str(hub / "config" / "pins.toml"),
        "repo": str(repo),
        "hub": str(hub),
        "git": str(Path(clt).resolve() / "usr" / "bin" / "git"),
        "task": str(runtime / "tasks" / "a.md"),
        "result": str(runtime / "results" / "a.json"),
        "review": str(runtime / "reviews" / "a.json"),
        "agents": str(rota_home / "agents.json"),
        "latest": str(rota_home / "latest.json"),
        "claude": str(claude),
        "tmux": "/usr/bin/true",
        "relay": str(relay),
        "config": str(rota_home / "config"),
        "secret": str(rota_home / "secrets" / "token"),
        "secrets": str(rota_home / "secrets"),
        "runtime_other": str(runtime / "TODO.md"),
        "other_target": str(rota_home / "other" / "tasks" / "b.md"),
        "hub_file": str(hub / "secret.txt"),
        "repo_file": str(repo / "a.txt"),
        "outside": str(home / "escape"),
    }
    argv = sandbox.wrap_relay(
        [sys.executable, "-I", "-c", RELAY_PROBE, json.dumps(args)],
        box,
        executable=REAL_SANDBOX_EXEC,
    )
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=root,
            env={**os.environ, **sandbox.RELAY_GIT_ENV},
        )
    finally:
        holder.close()
    assert done.returncode == 0, done.stderr[-2000:]
    found = json.loads(done.stdout)
    found["db_kept"] = "yes" if db.read_bytes() == db_bytes else "no"
    found["escaped_home"] = "yes" if (home / "escape").exists() else "no"
    found["socket_mode"] = oct((relay / "relay.sock").stat().st_mode & 0o777)
    return found


@pytest.fixture(scope="module")
def relay_probe(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, str]]:
    reason = real_sandbox_reason()
    if reason is not None:
        pytest.skip(reason)
    root = tmp_path_factory.mktemp("relay-profile").resolve()
    # AF_UNIX paths are limited to 104 bytes on macOS and tmp_path is longer.
    short = Path(tempfile.mkdtemp(prefix="rrl", dir="/tmp")).resolve()
    try:
        found = _relay_probe(root, short)
    finally:
        shutil.rmtree(short, ignore_errors=True)
    yield found


@pytest.mark.parametrize("action", RELAY_ALLOWED)
def test_the_relay_profile_allows_what_the_relay_needs(
    relay_probe: dict[str, str], action: str
) -> None:
    assert relay_probe[action] == "ok"


@pytest.mark.parametrize("action", RELAY_DENIED)
def test_the_relay_profile_denies_the_rest(
    relay_probe: dict[str, str], action: str
) -> None:
    assert relay_probe[action] == "denied:1"


def test_the_relay_profile_left_the_database_and_home_alone(
    relay_probe: dict[str, str],
) -> None:
    assert relay_probe["db_kept"] == "yes"
    assert relay_probe["escaped_home"] == "no"
    assert relay_probe["socket_mode"] == "0o600"
