"""rota hook <name>: Claude Code hook output only, always exit code 0."""

import inspect
import io
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from rota import cli, config, gate, guard, hooks, store
from rota.cli import main

HOOKS = {
    "session-start": "handle_session_start",
    "subagent-stop": "handle_subagent_stop",
    "notification": "handle_notification",
}

Run = Callable[..., tuple[int, str]]


@pytest.fixture(autouse=True)
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ROTA_HOME", str(home / "runtime"))
    for name in ("ROTA_HUB", "ROTA_TARGET", "ROTA_FAKE_AGENTS"):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Run:
    def call(name: str, stdin: object = "") -> tuple[int, str]:
        stream = io.StringIO(stdin) if isinstance(stdin, str) else stdin
        monkeypatch.setattr(sys, "stdin", stream)
        code = main(["hook", name])
        captured = capsys.readouterr()
        # Keep stderr for the test: reading the output must not discard it.
        sys.stderr.write(captured.err)
        return code, captured.out

    return call


def bash(command: str) -> str:
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})


def decision(out: str) -> str:
    assert out.endswith("\n") and out.count("\n") == 1, out
    data = json.loads(out)
    specific = data["hookSpecificOutput"]
    assert specific["hookEventName"] == "PreToolUse"
    assert specific["permissionDecisionReason"]
    return specific["permissionDecision"]


# pre-bash


def test_pre_bash_denies_with_one_json_line(run: Run) -> None:
    code, out = run("pre-bash", bash("codex exec x"))
    assert code == 0
    assert decision(out) == "deny"


def test_pre_bash_asks(run: Run) -> None:
    code, out = run("pre-bash", bash("rota resume m14-x"))
    assert code == 0
    assert decision(out) == "ask"


def test_pre_bash_prints_nothing_when_allowed(run: Run) -> None:
    assert run("pre-bash", bash("ls -la")) == (0, "")


def test_pre_bash_ignores_other_tools(run: Run) -> None:
    payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "x"}})
    assert run("pre-bash", payload) == (0, "")


@pytest.mark.parametrize("stdin", ["", "not json", "[]", '{"tool_name": "Bash"}'])
def test_pre_bash_fails_closed_on_bad_input(run: Run, stdin: str) -> None:
    code, out = run("pre-bash", stdin)
    assert code == 0
    assert decision(out) == "deny"


class BrokenStdin(io.StringIO):
    def read(self, size: int | None = -1) -> str:
        raise OSError("stdin is gone")


Failure = Callable[[], BaseException]

# Anything a handler or a stream can raise, including what Exception misses.
FAILURES: list[Failure] = [
    lambda: RuntimeError("bug"),
    lambda: KeyboardInterrupt(),
    lambda: SystemExit(1),
    lambda: SystemExit(0),
    lambda: BrokenPipeError(32, "Broken pipe"),
    lambda: MemoryError(),
]


def failure_id(error: Failure) -> str:
    value = error()
    return f"{type(value).__name__}{value.args[:1]}"


class Raising(io.StringIO):
    """A stream whose read, write or flush raises the given failure."""

    def __init__(
        self,
        *,
        read: Failure | None = None,
        write: Failure | None = None,
        flush: Failure | None = None,
    ) -> None:
        super().__init__()
        self.failures = {"read": read, "write": write, "flush": flush}

    def fail(self, method: str) -> None:
        failure = self.failures[method]
        if failure is not None:
            raise failure()

    def read(self, size: int | None = -1) -> str:
        self.fail("read")
        return ""

    def write(self, text: str) -> int:
        self.fail("write")
        return super().write(text)

    def flush(self) -> None:
        self.fail("flush")


RunTo = Callable[..., tuple[int, str]]


@pytest.fixture
def run_to(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> RunTo:
    """Run a hook with a given stdout stream; return the code and stderr."""

    def call(name: str, stdin: object, stdout: io.StringIO) -> tuple[int, str]:
        stream = io.StringIO(stdin) if isinstance(stdin, str) else stdin
        monkeypatch.setattr(sys, "stdin", stream)
        monkeypatch.setattr(sys, "stdout", stdout)
        code = main(["hook", name])
        err = capsys.readouterr().err
        # Keep stderr for the test: reading the output must not discard it.
        sys.stderr.write(err)
        return code, err

    return call


@pytest.mark.parametrize("error", FAILURES, ids=failure_id)
def test_pre_bash_denies_when_the_handler_raises_anything(
    run: Run, monkeypatch: pytest.MonkeyPatch, env: Path, error: Failure
) -> None:
    def broken(stdin_text: str, environ: Mapping[str, str], **kwargs: object) -> str:
        raise error()

    monkeypatch.setattr(guard, "handle", broken)
    code, out = run("pre-bash", bash("ls"))
    assert code == 0
    assert decision(out) == "deny"
    assert not (env / "runtime" / "hooks.log").exists()


@pytest.mark.parametrize("error", FAILURES, ids=failure_id)
def test_pre_bash_denies_when_stdin_raises_anything(
    run: Run, env: Path, error: Failure
) -> None:
    code, out = run("pre-bash", Raising(read=error))
    assert code == 0
    assert decision(out) == "deny"
    assert not (env / "runtime" / "hooks.log").exists()


@pytest.mark.parametrize("method", ["write", "flush"])
@pytest.mark.parametrize("error", FAILURES, ids=failure_id)
def test_pre_bash_exits_2_when_stdout_fails(
    run_to: RunTo, env: Path, error: Failure, method: str
) -> None:
    code, err = run_to("pre-bash", bash("codex exec"), Raising(**{method: error}))
    assert code == 2
    assert re.search("[가-힣]", err), err
    assert not (env / "runtime" / "hooks.log").exists()


def test_pre_bash_exits_2_even_when_stderr_fails_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(bash("codex exec")))
    monkeypatch.setattr(sys, "stdout", Raising(write=OSError))
    monkeypatch.setattr(sys, "stderr", Raising(write=OSError, flush=OSError))
    assert main(["hook", "pre-bash"]) == 2


def test_pre_bash_does_not_write_an_allowed_command(run_to: RunTo) -> None:
    assert run_to("pre-bash", bash("ls"), Raising(write=OSError, flush=OSError)) == (
        0,
        "",
    )


def test_pre_bash_fails_closed_when_stdin_cannot_be_read(run: Run) -> None:
    code, out = run("pre-bash", BrokenStdin())
    assert code == 0
    assert decision(out) == "deny"


def test_pre_bash_fails_closed_when_the_handler_raises(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(stdin_text: str, environ: Mapping[str, str], **kwargs: object) -> str:
        raise RuntimeError("bug")

    monkeypatch.setattr(guard, "handle", broken)
    code, out = run("pre-bash", bash("ls"))
    assert code == 0
    assert decision(out) == "deny"


def test_pre_bash_passes_stdin_and_the_environment(
    run: Run, monkeypatch: pytest.MonkeyPatch, env: Path
) -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    def fake(stdin_text: str, environ: Mapping[str, str], **kwargs: object) -> str:
        calls.append((stdin_text, dict(environ)))
        return '{"x": 1}'

    monkeypatch.setattr(guard, "handle", fake)
    assert run("pre-bash", "input text") == (0, '{"x": 1}\n')
    assert calls == [("input text", dict(os.environ))]
    assert calls[0][1]["HOME"] == str(env)


def test_pre_bash_reads_no_rota_settings_or_state(
    run: Run, monkeypatch: pytest.MonkeyPatch, env: Path, tmp_path: Path
) -> None:
    runtime = env / "runtime"
    runtime.mkdir()
    (runtime / "config").write_text("not = [valid", encoding="utf-8")
    monkeypatch.setenv("ROTA_HUB", str(tmp_path / "missing-hub"))

    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("pre-bash must not read rota settings or state")

    for module, name in (
        (config, "rota_home"),
        (config, "load_config"),
        (config, "load_targets"),
        (config, "state_db_path"),
        (store, "connect"),
    ):
        monkeypatch.setattr(module, name, forbidden)
    assert run("pre-bash", bash("ls")) == (0, "")
    code, out = run("pre-bash", bash("codex exec"))
    assert code == 0
    assert decision(out) == "deny"
    assert not (runtime / "state.db").exists()


AUDIT = """
import sys
seen = []
def audit(event, args):
    if event == "open" or event.startswith("sqlite3."):
        seen.append(f"{event} {args[0] if args else ''}")
sys.addaudithook(audit)
from rota import cli
if sys.argv[1] == "control":
    import sqlite3
    from rota import config
    open(config.rota_home() / "config").close()
    sqlite3.connect(config.rota_home() / "state.db").close()
code = cli.main(["hook", "pre-bash"])
print("\\n".join(seen), file=sys.stderr)
sys.exit(code)
"""


@pytest.mark.parametrize("mode", ["hook", "control"])
def test_pre_bash_opens_no_settings_or_state_file(
    env: Path, tmp_path: Path, mode: str
) -> None:
    """An audit hook sees every open and connect, however the code reaches it."""
    runtime = env / "runtime"
    hub = tmp_path / "hub"
    for directory in (runtime, hub):
        directory.mkdir()
    (runtime / "config").write_text("", encoding="utf-8")
    (hub / "targets.toml").write_text("", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-c", AUDIT, mode],
        input=bash("codex exec"),
        capture_output=True,
        text=True,
        env={**os.environ, "ROTA_HUB": str(hub)},
        check=True,
    )
    assert decision(done.stdout) == "deny"
    touched = [
        line
        for line in done.stderr.splitlines()
        if line.startswith("sqlite3.") or str(runtime) in line or str(hub) in line
    ]
    if mode == "control":
        assert any(line.startswith("open ") for line in touched)
        assert any(line.startswith("sqlite3.connect") for line in touched)
    else:
        assert touched == []


def test_pre_bash_works_with_a_relative_rota_home(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROTA_HOME", "relative")
    code, out = run("pre-bash", bash("codex exec"))
    assert code == 0
    assert decision(out) == "deny"


# the other hooks


@pytest.mark.parametrize("name", sorted(HOOKS))
def test_a_hook_calls_its_handler_with_stdin_and_the_environment(
    run: Run, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    def fake(stdin_text: str, environ: Mapping[str, str]) -> str:
        calls.append((stdin_text, dict(environ)))
        return '{"hookSpecificOutput": {}}'

    monkeypatch.setattr(hooks, HOOKS[name], fake)
    assert run(name, '{"a": 1}') == (0, '{"hookSpecificOutput": {}}\n')
    assert calls == [('{"a": 1}', dict(os.environ))]


@pytest.mark.parametrize("name", sorted(HOOKS))
def test_a_hook_prints_nothing_for_empty_output(
    run: Run, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(hooks, HOOKS[name], lambda stdin_text, environ: "")
    assert run(name, "{}") == (0, "")


def hook_log(env: Path) -> list[list[str]]:
    path = env / "runtime" / "hooks.log"
    if not path.exists():
        return []
    return [line.split(" ") for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("error", FAILURES, ids=failure_id)
@pytest.mark.parametrize("name", sorted(HOOKS))
def test_a_hook_logs_and_exits_0_when_its_handler_raises_anything(
    run: Run, monkeypatch: pytest.MonkeyPatch, env: Path, name: str, error: Failure
) -> None:
    def broken(stdin_text: str, environ: Mapping[str, str]) -> str:
        raise error()

    monkeypatch.setattr(hooks, HOOKS[name], broken)
    assert run(name, "{}") == (0, "")
    assert [line[1:] for line in hook_log(env)] == [[name, type(error()).__name__]]


@pytest.mark.parametrize("error", FAILURES, ids=failure_id)
@pytest.mark.parametrize("name", sorted(HOOKS))
def test_a_hook_logs_a_stdin_failure_and_reads_empty_input(
    run: Run, monkeypatch: pytest.MonkeyPatch, env: Path, name: str, error: Failure
) -> None:
    seen: list[str] = []

    def fake(stdin_text: str, environ: Mapping[str, str]) -> str:
        seen.append(stdin_text)
        return ""

    monkeypatch.setattr(hooks, HOOKS[name], fake)
    assert run(name, Raising(read=error)) == (0, "")
    assert seen == [""]
    assert [line[1:] for line in hook_log(env)] == [[name, type(error()).__name__]]


@pytest.mark.parametrize("method", ["write", "flush"])
@pytest.mark.parametrize("error", FAILURES, ids=failure_id)
@pytest.mark.parametrize("name", sorted(HOOKS))
def test_a_hook_logs_a_stdout_failure_and_exits_0(
    run_to: RunTo,
    monkeypatch: pytest.MonkeyPatch,
    env: Path,
    name: str,
    error: Failure,
    method: str,
) -> None:
    monkeypatch.setattr(hooks, HOOKS[name], lambda stdin_text, environ: '{"a": 1}')
    code, _ = run_to(name, "{}", Raising(**{method: error}))
    assert code == 0
    assert [line[1:] for line in hook_log(env)] == [[name, type(error()).__name__]]


@pytest.mark.parametrize("name", sorted(HOOKS))
def test_a_hook_exits_0_when_even_its_log_fails(
    run_to: RunTo, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv("ROTA_HOME", "relative")

    def broken(stdin_text: str, environ: Mapping[str, str]) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(hooks, HOOKS[name], broken)
    assert run_to(name, Raising(read=KeyboardInterrupt), Raising(write=OSError)) == (
        0,
        "",
    )


@pytest.mark.parametrize("name", sorted(HOOKS))
def test_a_hook_reads_empty_input_when_stdin_cannot_be_read(
    run: Run, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    seen: list[str] = []

    def fake(stdin_text: str, environ: Mapping[str, str]) -> str:
        seen.append(stdin_text)
        return ""

    monkeypatch.setattr(hooks, HOOKS[name], fake)
    assert run(name, BrokenStdin()) == (0, "")
    assert seen == [""]


def test_session_start_without_a_state_db_prints_nothing_and_creates_none(
    run: Run, env: Path
) -> None:
    assert run("session-start", "{}") == (0, "")
    assert not (env / "runtime" / "state.db").exists()


def test_subagent_stop_writes_the_target_log(
    run: Run, monkeypatch: pytest.MonkeyPatch, env: Path
) -> None:
    monkeypatch.setenv("ROTA_TARGET", "sample")
    payload = {"agent_type": "rota-reviewer", "last_assistant_message": "done"}
    assert run("subagent-stop", json.dumps(payload)) == (0, "")
    log = config.target_paths(env / "runtime", "sample").logs / "subagents.log"
    assert log.read_text(encoding="utf-8").endswith(" rota-reviewer done\n")


def test_an_unknown_hook_is_a_usage_error(run: Run) -> None:
    code, out = run("nosuch", "{}")
    assert code == 64
    assert json.loads(out)["error"] == "usage"


# a real process, as Claude Code runs it


def test_a_process_denies_without_any_rota_setup(tmp_path: Path) -> None:
    environ = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "ROTA_HOME": "relative",
    }
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "from rota.cli import main; raise SystemExit(main())",
            "hook",
            "pre-bash",
        ],
        input=bash("codex exec x"),
        capture_output=True,
        text=True,
        env=environ,
        cwd=tmp_path,
    )
    assert process.returncode == 0, process.stderr
    assert decision(process.stdout) == "deny"


def test_a_process_exits_2_when_stdout_is_a_closed_pipe(tmp_path: Path) -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        process = subprocess.run(
            [
                sys.executable,
                "-c",
                "from rota.cli import main; raise SystemExit(main())",
                "hook",
                "pre-bash",
            ],
            input=bash("codex exec x").encode(),
            stdout=write_end,
            stderr=subprocess.PIPE,
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(tmp_path),
                "ROTA_HOME": "relative",
            },
            cwd=tmp_path,
        )
    finally:
        os.close(write_end)
    assert process.returncode == 2, process.stderr
    assert re.search("[가-힣]", process.stderr.decode("utf-8")), process.stderr


# where the hook logic lives


@pytest.mark.parametrize("name", ["pre-bash", "pre-patch", *sorted(HOOKS)])
def test_rota_hook_delegates_to_hooks_run_hook(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    calls: list[str] = []

    def fake(hook: str, **kwargs: object) -> int:
        calls.append(hook)
        return 7

    monkeypatch.setattr(hooks, "run_hook", fake)
    assert main(["hook", name]) == 7
    assert calls == [name]


def test_the_cli_keeps_no_hook_logic() -> None:
    assert not hasattr(cli, "_hook")


def test_the_hook_runner_is_on_a_safety_path() -> None:
    """A change to hook failure handling must need the user's own check."""
    hub = Path(__file__).resolve().parents[2]
    targets = tomllib.loads((hub / "targets.toml").read_text(encoding="utf-8"))
    safety = targets["targets"]["rota"]["safety_paths"]
    for function in (hooks.run_hook, guard.handle):
        source = Path(inspect.getsourcefile(function) or "").resolve()
        path = source.relative_to(hub).as_posix()
        assert any(gate.glob_matches(path, entry) for entry in safety), path


# Input wait hooks (m-p5-input-wait)

WAIT_HOOKS = (
    "permission-request",
    "post-tool-use",
    "post-tool-use-failure",
    "user-prompt-submit",
    "stop",
    "session-end",
)


def test_the_wait_hooks_are_accepted_names() -> None:
    assert set(WAIT_HOOKS) <= set(cli._HOOK_NAMES)
    assert set(WAIT_HOOKS) - {"permission-request"} == set(hooks.END_HOOKS)


def wait_kinds(env: Path) -> list[tuple[str, str]]:
    conn = store.connect(config.state_db_path(env / "runtime"))
    try:
        return conn.execute("SELECT kind, note FROM events ORDER BY id").fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("end", WAIT_HOOKS[1:])
def test_a_wait_runs_end_to_end_through_rota_hook(
    run: Run, env: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    monkeypatch.setenv("ROTA_TARGET", "sample")
    store.connect(config.state_db_path(env / "runtime")).close()
    payload = json.dumps({"session_id": "s-1", "tool_name": "Bash"})
    assert run("permission-request", payload) == (0, "")
    assert run(end, payload) == (0, "")
    assert wait_kinds(env) == [
        ("wait_start", "permission_request"),
        ("wait_end", hooks.END_HOOKS[end]),
    ]


@pytest.mark.parametrize("name", WAIT_HOOKS)
def test_a_wait_hook_never_blocks_on_bad_input(run: Run, name: str) -> None:
    assert run(name, "not json") == (0, "")


# Codex main: pre-bash --agent and pre-patch (technical design 5.6, m-guard-codex)


@pytest.fixture
def run_argv(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Callable[..., tuple[int, str]]:
    def call(argv: list[str], stdin: object = "") -> tuple[int, str]:
        stream = io.StringIO(stdin) if isinstance(stdin, str) else stdin
        monkeypatch.setattr(sys, "stdin", stream)
        code = main(["hook", *argv])
        captured = capsys.readouterr()
        sys.stderr.write(captured.err)
        return code, captured.out

    return call


def reason(out: str) -> str:
    return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    ["rota resume m-x", "rota kill m-x", "rota selfcheck --apply codex"],
)
def test_pre_bash_for_codex_denies_what_claude_asks(
    run_argv: Callable[..., tuple[int, str]], command: str
) -> None:
    code, claude_out = run_argv(["pre-bash", "--agent", "claude"], bash(command))
    assert code == 0
    assert decision(claude_out) == "ask"
    code, out = run_argv(["pre-bash", "--agent", "codex"], bash(command))
    assert code == 0
    assert decision(out) == "deny"
    assert reason(out) == "사용자 승인 필요: " + reason(claude_out)


def test_pre_bash_without_agent_still_asks(
    run_argv: Callable[..., tuple[int, str]],
) -> None:
    code, out = run_argv(["pre-bash"], bash("rota resume m-x"))
    assert code == 0
    assert decision(out) == "ask"


def test_pre_bash_for_codex_keeps_deny_and_allow(
    run_argv: Callable[..., tuple[int, str]],
) -> None:
    code, out = run_argv(["pre-bash", "--agent", "codex"], bash("git push -f origin x"))
    assert (code, decision(out)) == (0, "deny")
    assert run_argv(["pre-bash", "--agent", "codex"], bash("ls")) == (0, "")


@pytest.mark.parametrize("agent", ["gpt", "", "Codex"])
def test_pre_bash_with_an_unknown_agent_denies(
    run_argv: Callable[..., tuple[int, str]], agent: str
) -> None:
    code, out = run_argv(["pre-bash", "--agent", agent], bash("ls"))
    assert code == 0
    assert decision(out) == "deny"


def patch_input(command: str, *, cwd: str, tool: str = "apply_patch") -> str:
    return json.dumps(
        {"tool_name": tool, "cwd": cwd, "tool_input": {"command": command}}
    )


SAMPLE = (
    "*** Begin Patch\n*** Add File: notes/new.txt\n+x\n*** Update File: data.txt\n"
    "@@\n-fixture line\n+fixture line 2\n*** End Patch"
)


def test_pre_patch_allows_the_measured_sample(
    run_argv: Callable[..., tuple[int, str]], env: Path
) -> None:
    assert run_argv(["pre-patch"], patch_input(SAMPLE, cwd=str(env / "repo"))) == (
        0,
        "",
    )


def test_pre_patch_denies_a_secrets_path(
    run_argv: Callable[..., tuple[int, str]], env: Path
) -> None:
    text = "*** Begin Patch\n*** Add File: ~/.rota/secrets/k\n+x\n*** End Patch"
    code, out = run_argv(["pre-patch"], patch_input(text, cwd=str(env / "repo")))
    assert code == 0
    assert decision(out) == "deny"


def test_pre_patch_ignores_other_tools(
    run_argv: Callable[..., tuple[int, str]], env: Path
) -> None:
    text = "*** Begin Patch\n*** Add File: ~/.rota/secrets/k\n+x\n*** End Patch"
    payload = patch_input(text, cwd=str(env), tool="Bash")
    assert run_argv(["pre-patch"], payload) == (0, "")


@pytest.mark.parametrize(
    "stdin", ["", "not json", "[]", '{"tool_name": "apply_patch"}']
)
def test_pre_patch_fails_closed_on_bad_input(
    run_argv: Callable[..., tuple[int, str]], stdin: str
) -> None:
    code, out = run_argv(["pre-patch"], stdin)
    assert code == 0
    assert decision(out) == "deny"


@pytest.mark.parametrize("error", FAILURES, ids=failure_id)
def test_pre_patch_denies_when_the_handler_raises_anything(
    run_argv: Callable[..., tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
    env: Path,
    error: Failure,
) -> None:
    def broken(stdin_text: str, environ: Mapping[str, str]) -> str:
        raise error()

    monkeypatch.setattr(guard, "handle_patch", broken)
    code, out = run_argv(["pre-patch"], patch_input(SAMPLE, cwd=str(env)))
    assert code == 0
    assert decision(out) == "deny"
    assert not (env / "runtime" / "hooks.log").exists()


@pytest.mark.parametrize("error", FAILURES, ids=failure_id)
def test_pre_patch_denies_when_stdin_raises_anything(
    run_argv: Callable[..., tuple[int, str]], env: Path, error: Failure
) -> None:
    code, out = run_argv(["pre-patch"], Raising(read=error))
    assert code == 0
    assert decision(out) == "deny"
    assert not (env / "runtime" / "hooks.log").exists()


@pytest.mark.parametrize("method", ["write", "flush"])
@pytest.mark.parametrize("error", FAILURES, ids=failure_id)
def test_pre_patch_exits_2_when_stdout_fails(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env: Path,
    error: Failure,
    method: str,
) -> None:
    text = "*** Begin Patch\n*** Delete File: ~/.rota/secrets/k\n*** End Patch"
    monkeypatch.setattr(sys, "stdin", io.StringIO(patch_input(text, cwd=str(env))))
    monkeypatch.setattr(sys, "stdout", Raising(**{method: error}))
    code = main(["hook", "pre-patch"])
    err = capsys.readouterr().err
    sys.stderr.write(err)
    assert code == 2
    assert re.search("[가-힣]", err), err
    assert not (env / "runtime" / "hooks.log").exists()


def test_pre_patch_exits_2_even_when_stderr_fails_too(
    monkeypatch: pytest.MonkeyPatch, env: Path
) -> None:
    text = "*** Begin Patch\n*** Delete File: ~/.rota/secrets/k\n*** End Patch"
    monkeypatch.setattr(sys, "stdin", io.StringIO(patch_input(text, cwd=str(env))))
    monkeypatch.setattr(sys, "stdout", Raising(write=OSError))
    monkeypatch.setattr(sys, "stderr", Raising(write=OSError, flush=OSError))
    assert main(["hook", "pre-patch"]) == 2


@pytest.mark.parametrize("argv", [["pre-patch"], ["pre-bash", "--agent", "codex"]])
def test_codex_guards_read_no_rota_settings_or_state(
    run_argv: Callable[..., tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
    env: Path,
    tmp_path: Path,
    argv: list[str],
) -> None:
    runtime = env / "runtime"
    runtime.mkdir()
    (runtime / "config").write_text("not = [valid", encoding="utf-8")
    monkeypatch.setenv("ROTA_HUB", str(tmp_path / "missing-hub"))

    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("guards must not read rota settings or state")

    for module, name in (
        (config, "rota_home"),
        (config, "load_config"),
        (config, "load_targets"),
        (config, "state_db_path"),
        (store, "connect"),
    ):
        monkeypatch.setattr(module, name, forbidden)
    secret = "*** Begin Patch\n*** Add File: ~/.rota/secrets/k\n+x\n*** End Patch"
    stdin = (
        patch_input(secret, cwd=str(env))
        if argv[0] == "pre-patch"
        else bash("rota kill a")
    )
    code, out = run_argv(argv, stdin)
    assert code == 0
    assert decision(out) == "deny"
    assert not (runtime / "state.db").exists()


PATCH_AUDIT = """
import sys
seen = []
def audit(event, args):
    if event == "open" or event.startswith("sqlite3."):
        seen.append(f"{event} {args[0] if args else ''}")
sys.addaudithook(audit)
from rota import cli
code = cli.main(["hook", *sys.argv[1:]])
print("\\n".join(seen), file=sys.stderr)
sys.exit(code)
"""


@pytest.mark.parametrize("argv", [["pre-patch"], ["pre-bash", "--agent", "codex"]])
def test_codex_guards_open_no_settings_or_state_file(
    env: Path, tmp_path: Path, argv: list[str]
) -> None:
    runtime = env / "runtime"
    hub = tmp_path / "hub"
    for directory in (runtime, hub):
        directory.mkdir()
    (runtime / "config").write_text("", encoding="utf-8")
    (hub / "targets.toml").write_text("", encoding="utf-8")
    secret = "*** Begin Patch\n*** Add File: ~/.rota/secrets/k\n+x\n*** End Patch"
    stdin = (
        patch_input(secret, cwd=str(env))
        if argv[0] == "pre-patch"
        else bash("rota kill a")
    )
    done = subprocess.run(
        [sys.executable, "-c", PATCH_AUDIT, *argv],
        input=stdin,
        capture_output=True,
        text=True,
        env={**os.environ, "ROTA_HUB": str(hub)},
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert decision(done.stdout) == "deny"
    touched = [
        line
        for line in done.stderr.splitlines()
        if line.startswith("sqlite3.") or str(runtime) in line or str(hub) in line
    ]
    assert touched == []


def test_rota_hook_passes_the_agent_to_run_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []

    def fake(hook: str, **kwargs: object) -> int:
        calls.append((hook, kwargs.get("agent")))
        return 7

    monkeypatch.setattr(hooks, "run_hook", fake)
    assert main(["hook", "pre-bash", "--agent", "codex"]) == 7
    assert main(["hook", "pre-bash"]) == 7
    assert main(["hook", "pre-patch"]) == 7
    assert calls == [("pre-bash", "codex"), ("pre-bash", None), ("pre-patch", None)]


# Unknown --agent values close every hook (m-hook-agent-closed)

UNKNOWN_AGENTS = ["gpt", "", "Codex"]


@pytest.mark.parametrize("agent", UNKNOWN_AGENTS)
def test_pre_patch_with_an_unknown_agent_denies_without_judging(
    run_argv: Callable[..., tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
    env: Path,
    agent: str,
) -> None:
    calls: list[str] = []

    def judged(stdin_text: str, environ: Mapping[str, str]) -> str:
        calls.append(stdin_text)
        return ""

    monkeypatch.setattr(guard, "handle_patch", judged)
    code, out = run_argv(
        ["pre-patch", "--agent", agent], patch_input(SAMPLE, cwd=str(env / "repo"))
    )
    assert code == 0
    assert decision(out) == "deny"
    assert out == guard._PATCH_FAILURE_OUTPUT + "\n"
    assert calls == []
    assert not (env / "runtime" / "hooks.log").exists()


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_pre_patch_with_a_known_agent_still_judges(
    run_argv: Callable[..., tuple[int, str]], env: Path, agent: str
) -> None:
    payload = patch_input(SAMPLE, cwd=str(env / "repo"))
    assert run_argv(["pre-patch", "--agent", agent], payload) == (0, "")
    text = "*** Begin Patch\n*** Add File: ~/.rota/secrets/k\n+x\n*** End Patch"
    code, out = run_argv(
        ["pre-patch", "--agent", agent], patch_input(text, cwd=str(env / "repo"))
    )
    assert (code, decision(out)) == (0, "deny")


HANDLERS = (
    "handle_session_start",
    "handle_subagent_stop",
    "handle_notification",
    "handle_permission_request",
    "handle_wait_end",
    "handle_codex_stop",
)


@pytest.mark.parametrize("agent", UNKNOWN_AGENTS)
@pytest.mark.parametrize(
    "name",
    [
        "stop",
        "session-start",
        "subagent-stop",
        "notification",
        "permission-request",
        "post-tool-use",
        "user-prompt-submit",
        "session-end",
    ],
)
def test_other_hooks_with_an_unknown_agent_run_no_handler_and_log(
    run_argv: Callable[..., tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
    env: Path,
    name: str,
    agent: str,
) -> None:
    calls: list[str] = []
    for handler in HANDLERS:
        monkeypatch.setattr(
            hooks,
            handler,
            lambda *a, _h=handler, **k: calls.append(_h) or "OUT",
        )
    assert run_argv([name, "--agent", agent], "{}") == (0, "")
    assert calls == []
    log = (env / "runtime" / "hooks.log").read_text(encoding="utf-8")
    lines = log.splitlines()
    assert len(lines) == 1
    assert lines[0].endswith(f" {name} unknown_agent")


@pytest.mark.parametrize("agent", UNKNOWN_AGENTS)
def test_stop_with_an_unknown_agent_records_no_wait(
    run_argv: Callable[..., tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
    env: Path,
    agent: str,
) -> None:
    recorded: list[str] = []
    monkeypatch.setattr(hooks, "end_wait", lambda *a, **k: recorded.append("end"))
    monkeypatch.setattr(hooks, "start_wait", lambda *a, **k: recorded.append("start"))
    assert run_argv(["stop", "--agent", agent], "{}") == (0, "")
    assert recorded == []
