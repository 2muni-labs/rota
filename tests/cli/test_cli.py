import fcntl
import functools
import importlib.metadata
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tomllib
import urllib.request
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rota import (
    config,
    credentials,
    doctor,
    events,
    gate,
    gc,
    github,
    lifecycle,
    notify,
    prflow,
    render,
    review,
    sandbox,
    scheduler,
    service,
    store,
    versions,
    waiter,
    watch,
)
from rota import launcher as launcher_module
from rota.cli import main
from rota.doctor import DoctorReport
from rota.gate import GateReport, GateStatus
from rota.gc import GcReport
from rota.github import (
    CheckResult,
    Comparison,
    GitHubError,
    LabelEvent,
    PullRequestStatus,
    RequiredChecks,
    ReviewState,
)
from rota.gitops import GitError, LeaseRejectedError
from rota.models import (
    CheckLevel,
    DoctorCheck,
    Effort,
    FailureReason,
    Grade,
    Lane,
    Outcome,
    Run,
    Task,
    TaskState,
)
from rota.prflow import PullRequestFlowError, PullRequestReport, UpdateReport
from rota.service import RestoreReport, ServiceReport
from transitions import check_call

HUB_SOURCE = Path(__file__).resolve().parents[2]
TARGET = "sample"
TASK = "feat-x"
TITLE = "Add feature X"
URL = "https://github.com/owner/sample/pull/7"
TOKEN = "gh" + "s_" + "t0ken" * 8
CHANGED = "src/fake_change.py"
USAGE = 64
INTERNAL = 70

Call = Callable[..., tuple[int, dict[str, object]]]


def spec_text(
    task_id: str = TASK,
    *,
    target: str = TARGET,
    depends_on: tuple[str, ...] = (),
    review: bool = False,
    modify: str = "src/**",
    lane: str = "B",
) -> str:
    dependencies = ", ".join(f'"{item}"' for item in depends_on)
    agent = (
        ['model = "gpt-6.1-sol"', 'effort = "medium"']
        if lane == "B"
        else ['model = "sonnet"']
    )
    lines = [
        "+++",
        f'id = "{task_id}"',
        f'title = "{TITLE}"',
        f'target = "{target}"',
        'grade = "L2"',
        f'lane = "{lane}"',
        *agent,
        "timeout_min = 5",
        f'modify = ["{modify}"]',
        'read = ["src/**"]',
        'verify = "true"',
        f"depends_on = [{dependencies}]",
    ]
    if review:
        lines.append("review = true")
    lines.extend(["+++", "", "# Purpose", "", "Test.", ""])
    return "\n".join(lines)


def review_text(
    task_id: str = TASK, *, block: bool = False, covered: tuple[str, ...] = ()
) -> str:
    coverage = [{"path": path, "checked": "확인"} for path in covered]
    return json.dumps(
        {
            **({"coverage": coverage} if covered else {}),
            "task_id": task_id,
            "reviewer": "claude-reviewer",
            "verdict": "BLOCK" if block else "PASS",
            "findings": (
                [{"severity": "P1", "path": CHANGED, "summary": "치명적 지적"}]
                if block
                else []
            ),
        },
        ensure_ascii=False,
    )


TRIAGE = f"""+++
[[decisions]]
severity = "P1"
path = "{CHANGED}"
verdict = "wrong_finding"
decision = "The finding misreads the spec."
+++
Checked against the spec.
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def write(path: Path, text: str = "x\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@dataclass(frozen=True, slots=True)
class Env:
    home: Path
    rota_home: Path
    hub: Path
    drafts: Path

    @property
    def paths(self) -> config.TargetPaths:
        return config.target_paths(self.rota_home, TARGET)

    @property
    def token_calls(self) -> Path:
        return self.rota_home / "token-calls"


@pytest.fixture(autouse=True)
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    home = tmp_path / "home"
    home.mkdir()
    hub = tmp_path / "hub"
    (hub / "tests").mkdir(parents=True)
    (hub / "tests" / "fake_agents").symlink_to(HUB_SOURCE / "tests" / "fake_agents")
    for part in (
        ("config", "subagent.md"),
        ("config", "pins.toml"),
        ("schemas", "result.json"),
    ):
        (hub / part[0]).mkdir(exist_ok=True)
        (hub / part[0] / part[1]).symlink_to(HUB_SOURCE.joinpath(*part))
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = t\n\temail = t@example.com\n[init]\n\tdefaultBranch = main\n",
        encoding="utf-8",
    )
    values = {
        "HOME": str(home),
        "ROTA_HOME": str(home / "runtime"),
        "ROTA_HUB": str(hub),
        "ROTA_FAKE_AGENTS": "1",
        "ROTA_FAKE_SCENARIO": "success",
        "ROTA_FAKE_PYTHON": sys.executable,
        "CODEX_HOME": str(home / ".codex"),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    for name in ("ROTA_TARGET", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return Env(
        home=home, rota_home=home / "runtime", hub=hub, drafts=tmp_path / "drafts"
    )


@pytest.fixture
def rota(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Call:
    def call(
        *args: str, stdin: str = "", unchecked: bool = False
    ) -> tuple[int, dict[str, object]]:
        rota_home = Path(os.environ.get("ROTA_HOME", "relative"))
        if rota_home.is_absolute():
            check_call(config.state_db_path(rota_home), args, unchecked=unchecked)
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        code = main(list(args))
        captured = capsys.readouterr()
        # Keep stderr for the test: reading the output must not discard warnings.
        sys.stderr.write(captured.err)
        out = captured.out
        assert out.endswith("\n") and out.count("\n") == 1, out
        return code, json.loads(out)

    return call


def test_the_rota_fixture_keeps_stderr_for_the_test(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    insert(env, state=TaskState.PREPARED)

    def failed(path: Path, text: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(render, "write_todo", failed)
    code, data = rota("next")
    assert code == 0, data
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "TODO.md 갱신 실패" in captured.err
    assert "disk full" in captured.err


def assert_error(result: tuple[int, dict[str, object]], code: int, error: str) -> None:
    assert result[0] == code, result
    data = result[1]
    assert data["ok"] is False
    assert data["error"] == error
    assert re.search("[가-힣]", str(data["message"]))


@pytest.fixture
def repo(env: Env, tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    path = env.home / "repo"
    path.mkdir()
    git(path, "init", "-q")
    write(path / "src" / "app.py", "base\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")
    git(path, "remote", "add", "origin", str(remote))
    git(path, "push", "-q", "origin", "main")
    return path


def add_args(repo: Path, name: str = TARGET, setup: str = "true") -> tuple[str, ...]:
    return (
        "target",
        "add",
        str(repo),
        "--name",
        name,
        "--github",
        "owner/sample",
        "--setup",
        setup,
        "--test",
        "true",
        "--lint",
        "true",
    )


@pytest.fixture
def target(rota: Call, repo: Path) -> None:
    code, data = rota(*add_args(repo))
    assert code == 0, data


def draft(env: Env, text: str | None = None, name: str = "draft.md") -> Path:
    path = env.drafts / name
    write(path, spec_text() if text is None else text)
    return path


def add_token_script(env: Env, *, output: str = TOKEN, code: int = 0) -> None:
    script = env.rota_home / "bin" / "ghapp-token.sh"
    write(
        script,
        "#!/bin/sh\n"
        f"echo called >> '{env.token_calls}'\n"
        f"printf '%s\\n' '{output}'\n"
        "echo 'stderr-secret' >&2\n"
        f"exit {code}\n",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


def prepare(rota: Call, env: Env, text: str | None = None) -> Path:
    spec = spec_text() if text is None else text
    name = re.search(r'^id = "(.+)"$', spec, re.MULTILINE).group(1)
    code, data = rota("prepare", str(draft(env, spec, f"{name}.draft.md")))
    assert code == 0, data
    return Path(str(data["worktree"]))


def commit_tests(worktree: Path) -> str:
    write(worktree / "tests" / "test_x.py")
    git(worktree, "add", ".")
    git(worktree, "commit", "-qm", "tests")
    return git(worktree, "rev-parse", "HEAD")


def reserve(rota: Call, env: Env, text: str | None = None) -> Path:
    worktree = prepare(rota, env, text)
    commit_tests(worktree)
    task_id = worktree.name
    code, data = rota("dispatch", task_id)
    assert code == 0, data
    assert data["state"] == "reserved"
    return worktree


def judge(rota: Call, env: Env, text: str | None = None) -> Path:
    worktree = reserve(rota, env, text)
    code, data = rota("run", worktree.name)
    assert code == 0, data
    return worktree


def make_ready(rota: Call, env: Env) -> Path:
    worktree = judge(rota, env)
    code, data = rota("gate", TASK)
    assert code == 0, data
    assert data["state"] == "ready"
    return worktree


def make_reviewing(rota: Call, env: Env) -> Path:
    worktree = judge(rota, env, spec_text(review=True))
    code, data = rota("gate", TASK)
    assert code == 0, data
    assert data["state"] == "reviewing"
    return worktree


def connect(env: Env) -> sqlite3.Connection:
    return store.connect(config.state_db_path(env.rota_home))


def state_of(env: Env, task_id: str = TASK) -> TaskState:
    conn = connect(env)
    try:
        task = store.get_task(conn, task_id)
    finally:
        conn.close()
    assert task is not None
    return task.state


def insert(
    env: Env,
    task_id: str = TASK,
    state: TaskState = TaskState.PR_OPEN,
    *,
    target: str = TARGET,
    pr_url: str | None = None,
    depends_on: tuple[str, ...] = (),
) -> None:
    conn = connect(env)
    try:
        store.insert_task(
            conn,
            Task(
                id=task_id,
                target=target,
                title=TITLE,
                grade=Grade.L2,
                lane=Lane.B,
                model="gpt-6.1-sol",
                effort=Effort.MEDIUM,
                state=state,
                timeout_sec=300,
                depends_on=depends_on,
                pr_url=pr_url,
                created_at="2026-01-01T00:00:00+00:00",
                updated_at="2026-01-01T00:00:00+00:00",
            ),
        )
    finally:
        conn.close()


# Output contract and entry point


def test_the_console_script_points_at_main() -> None:
    data = tomllib.loads((HUB_SOURCE / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["scripts"]["rota"] == "rota.cli:main"


def run_process(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from rota.cli import main; raise SystemExit(main())",
            *args,
        ],
        capture_output=True,
        text=True,
        env=os.environ,
    )


def test_a_process_prints_one_json_line_and_exits_zero() -> None:
    process = run_process("status")
    assert process.returncode == 0, process.stderr
    assert process.stdout.count("\n") == 1
    assert json.loads(process.stdout)["ok"] is True


def test_a_process_with_a_bad_command_prints_json_and_exits_64() -> None:
    process = run_process("nosuch")
    assert process.returncode == USAGE
    assert process.stdout.count("\n") == 1
    assert json.loads(process.stdout)["error"] == "usage"


def test_help_exits_zero() -> None:
    assert run_process("--help").returncode == 0


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("nosuch",),
        ("gate",),
        ("review",),
        ("review", "save"),
        ("target",),
        ("target", "add"),
        ("status", "extra"),
        ("resume", TASK, "--nosuch"),
        ("kill",),
        ("kill", TASK, "extra"),
        ("review", TASK),
        ("review", TASK, "--by"),
        ("review", TASK, "--by", "claude"),
        ("review", "--by", "codex"),
        ("review", TASK, "--by", "codex", "extra"),
    ],
)
def test_bad_arguments_are_a_usage_error(rota: Call, args: tuple[str, ...]) -> None:
    assert_error(rota(*args), USAGE, "usage")


def test_an_unexpected_error_is_internal(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failed(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(store, "list_tasks", failed)
    assert_error(rota("status"), INTERNAL, "internal")


@pytest.mark.parametrize(
    "args",
    [
        ("dispatch", TASK),
        ("run", TASK),
        ("gate", TASK),
        ("pr", TASK),
        ("update", TASK),
        ("close", TASK),
        ("discard", TASK),
        ("retry", TASK),
        ("resume", TASK),
        ("review", "save", TASK),
    ],
)
def test_an_unknown_task_is_refused_before_a_token_is_issued(
    rota: Call, env: Env, args: tuple[str, ...]
) -> None:
    add_token_script(env)
    assert_error(rota(*args), USAGE, "refused")
    assert not env.token_calls.exists()


# Hub location


NEEDS_HUB = [
    ("target", "add", "/x", "--name", "n", "--github", "o/r"),
    ("prepare", "/x.md"),
    ("run", TASK),
    ("gate", TASK),
    ("pr", TASK),
    ("update", TASK),
    ("close", TASK),
    ("discard", TASK),
    ("review", TASK, "--by", "codex"),
]


@pytest.mark.parametrize("args", NEEDS_HUB)
def test_commands_reading_targets_need_the_hub(
    rota: Call, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    monkeypatch.delenv("ROTA_HUB")
    monkeypatch.delenv("ROTA_FAKE_AGENTS")
    full = (*args, "--setup", "s", "--test", "t", "--lint", "l")
    assert_error(rota(*(full if args[0] == "target" else args)), USAGE, "usage")


def test_a_relative_hub_is_refused(rota: Call, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROTA_HUB", "relative/hub")
    assert_error(rota("gate", TASK), USAGE, "usage")


@pytest.mark.usefixtures("target")
def test_other_commands_work_without_the_hub(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = prepare(rota, env)
    commit_tests(worktree)
    monkeypatch.delenv("ROTA_HUB")
    monkeypatch.delenv("ROTA_FAKE_AGENTS")
    assert rota("status")[0] == 0
    assert rota("next")[0] == 0
    assert rota("dispatch", TASK)[0] == 0


# Fake mode


@pytest.mark.parametrize("value", [None, "", "~/.rota", "~/.rota/", "HOME/.rota"])
def test_fake_agents_need_a_home_other_than_the_default(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv("ROTA_HOME")
    else:
        monkeypatch.setenv("ROTA_HOME", value.replace("HOME", str(env.home)))
    assert_error(rota("status"), USAGE, "usage")
    assert not (env.home / ".rota").exists()


def test_fake_agents_refuse_a_link_to_the_default_home(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    (env.home / ".rota").mkdir()
    link = env.home / "link"
    link.symlink_to(env.home / ".rota")
    monkeypatch.setenv("ROTA_HOME", str(link))
    assert_error(rota("status"), USAGE, "usage")
    assert list((env.home / ".rota").iterdir()) == []


def test_fake_agents_with_another_home_are_allowed(rota: Call, env: Env) -> None:
    assert rota("status")[0] == 0
    assert (env.rota_home / "state.db").exists()


@pytest.mark.parametrize("value", ["0", ""])
def test_the_default_home_is_allowed_without_fake_agents(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("ROTA_FAKE_AGENTS", value)
    monkeypatch.delenv("ROTA_HOME")
    assert rota("status")[0] == 0
    assert (env.home / ".rota" / "state.db").exists()


def test_a_relative_home_is_refused(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROTA_HOME", "relative/home")
    assert_error(rota("status"), USAGE, "usage")


# target add


def test_target_add_stores_a_home_relative_path(
    rota: Call, env: Env, repo: Path
) -> None:
    code, data = rota(*add_args(repo), "--shared", "uv.lock", "--shared", "docs/**")
    assert code == 0, data
    assert data == {"ok": True, "target": TARGET}
    stored = tomllib.loads((env.hub / "targets.toml").read_text(encoding="utf-8"))
    entry = stored["targets"][TARGET]
    assert entry["path"] == "~/repo"
    assert entry["default_branch"] == "main"
    assert entry["shared_paths"] == ["uv.lock", "docs/**"]
    assert env.paths.tasks.is_dir()


def test_target_add_takes_a_default_branch_and_a_relative_path(
    rota: Call, env: Env, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo)
    args = list(add_args(repo))
    args[2] = "."
    code, data = rota(*args, "--default-branch", "trunk")
    assert code == 0, data
    stored = tomllib.loads((env.hub / "targets.toml").read_text(encoding="utf-8"))
    assert stored["targets"][TARGET]["path"] == "~/repo"
    assert stored["targets"][TARGET]["default_branch"] == "trunk"


def test_target_add_refuses_a_path_outside_the_home(
    rota: Call, env: Env, tmp_path: Path
) -> None:
    assert_error(rota(*add_args(tmp_path)), USAGE, "refused")
    assert not (env.hub / "targets.toml").exists()


@pytest.mark.usefixtures("target")
def test_target_add_refuses_a_registered_name(rota: Call, repo: Path) -> None:
    assert_error(rota(*add_args(repo)), USAGE, "refused")


# prepare


@pytest.mark.usefixtures("target")
def test_prepare_reports_the_worktree_and_saves_the_spec(rota: Call, env: Env) -> None:
    code, data = rota("prepare", str(draft(env)))
    assert code == 0, data
    assert data["ok"] is True
    assert data["task_id"] == TASK
    assert data["state"] == "prepared"
    assert data["worktree"] == str(env.paths.worktrees / TASK)
    assert re.fullmatch("[0-9a-f]{40}", str(data["base_sha"]))
    assert Path(str(data["worktree"])).is_dir()
    assert (env.paths.tasks / f"{TASK}.md").read_text(encoding="utf-8") == spec_text()


def test_prepare_keeps_setup_output_out_of_stdout(
    rota: Call, env: Env, repo: Path
) -> None:
    assert rota(*add_args(repo, setup="echo noise; echo noise >&2"))[0] == 0
    assert rota("prepare", str(draft(env)))[0] == 0


def test_prepare_creates_runtime_directories_of_a_committed_target(
    rota: Call, env: Env, repo: Path
) -> None:
    write(
        env.hub / "targets.toml",
        f'[targets."{TARGET}"]\n'
        'path = "~/repo"\n'
        'github = "owner/sample"\n'
        'default_branch = "main"\n'
        'setup_command = "true"\n'
        'test_command = "true"\n'
        'lint_command = "true"\n',
    )
    assert not env.paths.root.exists()
    code, data = rota("prepare", str(draft(env)))
    assert code == 0, data
    assert env.paths.tasks.is_dir()


@pytest.mark.usefixtures("target")
def test_prepare_refuses_an_unregistered_target(rota: Call, env: Env) -> None:
    text = spec_text(target="other")
    assert_error(rota("prepare", str(draft(env, text))), USAGE, "refused")
    assert not (env.rota_home / "other").exists()


@pytest.mark.usefixtures("target")
def test_prepare_refuses_an_unreadable_spec(rota: Call, env: Env) -> None:
    assert_error(rota("prepare", str(env.drafts / "none.md")), USAGE, "refused")
    assert_error(rota("prepare", str(draft(env, "no front matter"))), USAGE, "refused")


@pytest.mark.usefixtures("target")
def test_prepare_refuses_a_spec_for_another_session_target(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROTA_TARGET", "other")
    assert_error(rota("prepare", str(draft(env))), USAGE, "refused")
    assert not (env.paths.worktrees / TASK).exists()


@pytest.mark.usefixtures("target")
def test_prepare_accepts_the_session_target(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    assert rota("prepare", str(draft(env)))[0] == 0


@pytest.mark.usefixtures("target")
def test_prepare_refuses_a_registered_id(rota: Call, env: Env) -> None:
    prepare(rota, env)
    assert_error(rota("prepare", str(draft(env))), USAGE, "refused")


def test_prepare_can_run_again_after_a_failed_setup(
    rota: Call, env: Env, repo: Path
) -> None:
    assert rota(*add_args(repo, setup="exit 3"))[0] == 0
    spec = draft(env)
    assert_error(rota("prepare", str(spec)), USAGE, "refused")
    assert not (env.paths.tasks / f"{TASK}.md").exists()
    targets = env.hub / "targets.toml"
    targets.write_text(
        targets.read_text(encoding="utf-8").replace("exit 3", "true"),
        encoding="utf-8",
    )
    assert rota("prepare", str(spec))[0] == 0


# dispatch


@pytest.mark.usefixtures("target")
def test_dispatch_reserves_a_tested_task(rota: Call, env: Env) -> None:
    commit_tests(prepare(rota, env))
    code, data = rota("dispatch", TASK)
    assert code == 0, data
    assert data == {
        "ok": True,
        "task_id": TASK,
        "state": "reserved",
        "waiting_for": [],
    }


@pytest.mark.usefixtures("target")
def test_dispatch_needs_a_test_commit(rota: Call, env: Env) -> None:
    prepare(rota, env)
    assert_error(rota("dispatch", TASK), USAGE, "refused")
    assert state_of(env) is TaskState.PREPARED


@pytest.mark.usefixtures("target")
def test_dispatch_refuses_a_reserved_task(rota: Call, env: Env) -> None:
    reserve(rota, env)
    assert_error(rota("dispatch", TASK), USAGE, "refused")
    assert state_of(env) is TaskState.RESERVED


@pytest.mark.usefixtures("target")
def test_dispatch_queues_a_task_waiting_on_a_dependency(rota: Call, env: Env) -> None:
    prepare(rota, env)
    text = spec_text("feat-y", depends_on=(TASK,))
    commit_tests(prepare(rota, env, text))
    code, data = rota("dispatch", "feat-y")
    assert code == 0, data
    assert data["state"] == "queued"
    assert data["waiting_for"] == [f"dep:{TASK}"]


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    "args",
    [
        ("dispatch", TASK),
        ("run", TASK),
        ("gate", TASK),
        ("retry", TASK),
        ("resume", TASK),
        ("discard", TASK),
        ("pr", TASK),
        ("update", TASK),
        ("close", TASK),
        ("review", "save", TASK),
    ],
)
def test_commands_refuse_a_task_of_another_session_target(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
) -> None:
    add_token_script(env)
    commit_tests(prepare(rota, env))
    monkeypatch.setenv("ROTA_TARGET", "other")
    assert_error(rota(*args, unchecked=True), USAGE, "refused")
    assert state_of(env) is TaskState.PREPARED
    assert not env.token_calls.exists()


# run


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("scenario", "code", "status", "reason", "state"),
    [
        ("success", 0, "DONE", None, "judging"),
        ("partial", 10, "PARTIAL", None, "judging"),
        ("report_missing", 20, "FAILED", "report_missing", "judging"),
        ("out_of_scope", 20, "FAILED", "out_of_scope", "judging"),
        ("blocked", 30, "BLOCKED", "spec_mismatch", "blocked"),
        ("usage_limit", 40, "BLOCKED_QUOTA", None, "blocked"),
    ],
)
def test_run_exits_by_outcome_and_settles_a_blocked_run(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    code: int,
    status: str,
    reason: str | None,
    state: str,
) -> None:
    reserve(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", scenario)
    result = rota("run", TASK)
    assert result[0] == code, result
    data = result[1]
    assert data["ok"] is True
    assert data["task_id"] == TASK
    assert data["status"] == status
    assert data["failure_reason"] == reason
    assert data["state"] == state
    assert state_of(env).value == state
    assert (env.paths.results / f"{TASK}.json").exists()


@pytest.mark.usefixtures("target")
def test_run_refuses_a_task_that_is_not_reserved(rota: Call, env: Env) -> None:
    prepare(rota, env)
    assert_error(rota("run", TASK, unchecked=True), USAGE, "refused")
    assert state_of(env) is TaskState.PREPARED


# gate


@pytest.mark.usefixtures("target")
def test_gate_passes_and_commits(rota: Call, env: Env) -> None:
    worktree = judge(rota, env)
    code, data = rota("gate", TASK)
    assert code == 0, data
    assert data["ok"] is True
    assert data["task_id"] == TASK
    assert data["passed"] is True
    assert data["state"] == "ready"
    assert data["failed_gate"] is None
    assert data["gates"] == {"G1": "passed", "G2": "passed", "G3": "passed"}
    assert git(worktree, "log", "-1", "--format=%s") == TITLE
    assert Path(str(data["log_path"])).parent == env.paths.logs


@pytest.mark.usefixtures("target")
def test_gate_sends_a_task_needing_review_to_reviewing(rota: Call, env: Env) -> None:
    make_reviewing(rota, env)
    assert state_of(env) is TaskState.REVIEWING


@pytest.mark.usefixtures("target")
def test_gate_failure_exits_20_and_returns_to_judging(rota: Call, env: Env) -> None:
    worktree = judge(rota, env)
    write(worktree / "outside" / "change.py")
    code, data = rota("gate", TASK)
    assert code == 20
    assert data["ok"] is True
    assert data["passed"] is False
    assert data["failed_gate"] == "G1"
    assert data["detail"]
    assert data["state"] == "judging"
    assert data["gates"]["G2"] == "not_run"


@pytest.mark.usefixtures("target")
def test_gate_refuses_a_task_with_the_wrong_state(rota: Call, env: Env) -> None:
    prepare(rota, env)
    assert_error(rota("gate", TASK, unchecked=True), USAGE, "refused")


# review save


@pytest.mark.usefixtures("target")
def test_review_save_with_pass_moves_to_ready(rota: Call, env: Env) -> None:
    make_reviewing(rota, env)
    code, data = rota("review", "save", TASK, stdin=review_text())
    assert code == 0, data
    assert data == {"ok": True, "task_id": TASK, "state": "ready"}
    assert env.paths.review_path(TASK).exists()


@pytest.mark.usefixtures("target")
def test_a_block_without_triage_stops_the_gate_until_retry(
    rota: Call, env: Env
) -> None:
    make_reviewing(rota, env)
    code, data = rota("review", "save", TASK, stdin=review_text(block=True))
    assert code == 0, data
    assert data["state"] == "judging"

    assert_error(rota("gate", TASK), USAGE, "refused")
    assert state_of(env) is TaskState.JUDGING

    code, data = rota("retry", TASK)
    assert code == 0, data
    assert data["state"] == "reserved"
    assert env.paths.review_path(TASK, 1).exists()
    assert rota("run", TASK)[0] == 0
    code, data = rota("gate", TASK)
    assert code == 0, data
    assert data["state"] == "reviewing"


@pytest.mark.usefixtures("target")
def test_review_save_with_triage_moves_to_ready(rota: Call, env: Env) -> None:
    make_reviewing(rota, env)
    triage = env.drafts / "triage.md"
    write(triage, TRIAGE)
    code, data = rota(
        "review",
        "save",
        TASK,
        "--triage",
        str(triage),
        stdin=review_text(block=True),
    )
    assert code == 0, data
    assert data["state"] == "ready"
    assert env.paths.triage_path(TASK).read_text(encoding="utf-8") == TRIAGE


@pytest.mark.usefixtures("target")
def test_review_save_refuses_bad_input(rota: Call, env: Env) -> None:
    make_reviewing(rota, env)
    assert_error(rota("review", "save", TASK, stdin="{not json"), USAGE, "refused")
    assert_error(
        rota(
            "review",
            "save",
            TASK,
            "--triage",
            str(env.drafts / "none.md"),
            stdin=review_text(block=True),
        ),
        USAGE,
        "refused",
    )
    assert state_of(env) is TaskState.REVIEWING
    assert not env.paths.review_path(TASK).exists()


@pytest.mark.usefixtures("target")
def test_review_save_needs_a_reviewing_task(rota: Call, env: Env) -> None:
    prepare(rota, env)
    assert_error(
        rota("review", "save", TASK, stdin=review_text(), unchecked=True),
        USAGE,
        "refused",
    )


def add_safety_path(env: Env, entry: str) -> None:
    targets = env.hub / "targets.toml"
    text = targets.read_text(encoding="utf-8")
    line = 'default_branch = "main"\n'
    assert text.count(line) == 1
    targets.write_text(
        text.replace(line, f'{line}safety_paths = ["{entry}"]\n'), encoding="utf-8"
    )


@pytest.mark.usefixtures("target")
def test_review_save_refuses_a_pass_without_coverage_of_a_safety_file(
    rota: Call, env: Env
) -> None:
    add_safety_path(env, CHANGED)
    make_reviewing(rota, env)
    refused = rota("review", "save", TASK, stdin=review_text())
    state = state_of(env)
    stored = env.paths.review_path(TASK).exists()
    saved = rota(
        "review", "save", TASK, stdin=review_text(covered=(CHANGED,)), unchecked=True
    )
    assert_error(refused, USAGE, "refused")
    assert CHANGED in str(refused[1]["message"])
    assert (state, stored) == (TaskState.REVIEWING, False)
    assert saved == (0, {"ok": True, "task_id": TASK, "state": "ready"})


# review --by codex


def make_codex_reviewing(rota: Call, env: Env) -> Path:
    """A Claude implementation (lane C) waiting for its cross-review."""
    worktree = judge(rota, env, spec_text(review=True, lane="C"))
    code, data = rota("gate", TASK)
    assert code == 0, data
    assert data["state"] == "reviewing"
    return worktree


def review_paths(env: Env) -> dict[str, str]:
    logs = env.paths.logs / "review"
    return {
        "log_path": str(logs / f"{TASK}.1.log"),
        "output_path": str(logs / f"{TASK}.1.out"),
        "diff_path": str(env.paths.reviews / f"{TASK}.diff"),
    }


def test_the_review_effort_is_policy_in_review_py() -> None:
    # The model is the recorded Codex model (ADR 0032), not a constant.
    assert review.REVIEW_EFFORT == "medium"
    assert not hasattr(review, "REVIEW_MODEL")


@pytest.mark.usefixtures("target")
def test_a_codex_pass_is_saved_and_moves_to_ready(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_codex_reviewing(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "review_pass")

    def no_token(*args: object, **kwargs: object) -> str:
        raise AssertionError("review must not issue a token")

    monkeypatch.setattr(credentials, "issue_token", no_token)
    code, data = rota("review", TASK, "--by", "codex")
    assert code == 0, data
    assert data == {
        "ok": True,
        "task_id": TASK,
        "outcome": "saved",
        "state": "ready",
        "exit_code": 0,
        **review_paths(env),
        "proxy_denials": 0,
    }
    assert state_of(env) is TaskState.READY
    saved = json.loads(env.paths.review_path(TASK).read_text(encoding="utf-8"))
    assert (saved["reviewer"], saved["verdict"]) == ("codex-review", "PASS")
    assert todo_state(env) == "ready"


@pytest.mark.usefixtures("target")
def test_a_codex_block_is_saved_with_exit_zero_and_moves_to_judging(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_codex_reviewing(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "review_block")
    code, data = rota("review", TASK, "--by", "codex")
    assert code == 0, data
    assert (data["outcome"], data["state"]) == ("saved", "judging")
    assert state_of(env) is TaskState.JUDGING
    assert todo_state(env) == "judging"


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("scenario", "outcome", "expected"),
    [
        ("review_invalid", "invalid", 20),
        ("review_fail", "failed", 20),
        ("review_usage_limit", "quota", 40),
    ],
)
def test_a_review_that_is_not_saved_keeps_reviewing(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    outcome: str,
    expected: int,
) -> None:
    make_codex_reviewing(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", scenario)
    code, data = rota("review", TASK, "--by", "codex", unchecked=True)
    assert code == expected, data
    assert data["ok"] is True
    assert (data["outcome"], data["state"]) == (outcome, "reviewing")
    assert state_of(env) is TaskState.REVIEWING
    assert not env.paths.review_path(TASK).exists()


@pytest.mark.usefixtures("target")
def test_the_review_runs_codex_with_the_recorded_model_and_policy_effort(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_codex_reviewing(rota, env)
    # Recorded after the task was prepared: the review follows the record.
    record_codex_model(env, "gpt-6.2-sol")
    args_file = env.home / "review-args.json"
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "review_args")
    monkeypatch.setenv("ROTA_FAKE_ARGS_FILE", str(args_file))
    code, data = rota("review", TASK, "--by", "codex")
    assert code == 0, data
    argv = json.loads(args_file.read_text(encoding="utf-8"))["argv"]
    assert argv[argv.index("-m") + 1] == "gpt-6.2-sol"
    assert "model_reasoning_effort=medium" in argv
    assert argv[argv.index("--sandbox") + 1] == "danger-full-access"


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("extra", "outcome"),
    [
        ({"ROTA_FAKE_NO_COMMANDS": "1"}, "invalid"),
        ({"ROTA_FAKE_PROXY": "fail"}, "failed"),
    ],
)
def test_a_review_without_commands_or_proxy_keeps_reviewing(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, str],
    outcome: str,
) -> None:
    make_codex_reviewing(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "review_pass")
    for name, value in extra.items():
        monkeypatch.setenv(name, value)
    code, data = rota("review", TASK, "--by", "codex", unchecked=True)
    assert code == 20, data
    assert (data["outcome"], data["state"], data["proxy_denials"]) == (
        outcome,
        "reviewing",
        0,
    )
    assert state_of(env) is TaskState.REVIEWING
    assert not env.paths.review_path(TASK).exists()


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("saved", 0),
        ("invalid", 20),
        ("failed", 20),
        ("timeout", 20),
        ("quota", 40),
    ],
)
def test_each_outcome_has_its_exit_code_and_the_call_is_exact(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    expected: int,
) -> None:
    make_codex_reviewing(rota, env)
    calls: list[dict[str, object]] = []

    def fake(
        conn: sqlite3.Connection, task_id: str, **options: object
    ) -> review.ReviewRun:
        calls.append({"task_id": task_id, **options})
        paths = env.paths
        return review.ReviewRun(
            task_id=task_id,
            outcome=review.ReviewOutcome(outcome),
            state=TaskState.REVIEWING,
            exit_code=None if outcome == "timeout" else 1,
            log_path=paths.logs / "review" / f"{task_id}.1.log",
            output_path=paths.logs / "review" / f"{task_id}.1.out",
            diff_path=paths.reviews / f"{task_id}.diff",
            proxy_denials=2,
        )

    monkeypatch.setattr(review, "run_codex_review", fake)
    code, data = rota("review", TASK, "--by", "codex", unchecked=True)
    assert code == expected, data
    assert data == {
        "ok": True,
        "task_id": TASK,
        "outcome": outcome,
        "state": "reviewing",
        "exit_code": None if outcome == "timeout" else 1,
        **review_paths(env),
        "proxy_denials": 2,
    }
    assert len(calls) == 1
    call = calls[0]
    assert set(call) == {
        "task_id",
        "target",
        "config",
        "paths",
        "environ",
        "model",
        "effort",
        "home",
        "rota_home",
    }
    assert call["task_id"] == TASK
    # Without an agents.json record, the pins default.
    assert call["model"] == "gpt-6.1-sol"
    assert call["effort"] == review.REVIEW_EFFORT
    assert call["paths"] == env.paths
    assert call["environ"] is os.environ
    assert call["home"] == env.home
    assert call["rota_home"] == env.rota_home
    assert call["target"].name == TARGET
    assert isinstance(call["config"], config.Config)


@pytest.mark.usefixtures("target")
def test_codex_reviews_a_codex_implementation_as_same_provider(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Technical design 5.6 (ADR 0049 D6): lane B gets a same-provider review
    # one effort step away from the implementation's medium.
    make_reviewing(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "review_pass")
    efforts: list[object] = []
    real = review.run_codex_review

    def spy(conn: sqlite3.Connection, task_id: str, **options: object) -> object:
        efforts.append(options["effort"])
        return real(conn, task_id, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(review, "run_codex_review", spy)
    code, data = rota("review", TASK, "--by", "codex")
    assert code == 0, data
    assert (data["outcome"], data["state"]) == ("saved", "ready")
    assert efforts == ["high"]
    assert state_of(env) is TaskState.READY
    saved = json.loads(env.paths.review_path(TASK).read_text(encoding="utf-8"))
    assert (saved["reviewer"], saved["same_provider"]) == ("codex-review", True)


@pytest.mark.usefixtures("target")
def test_codex_review_needs_a_reviewing_task(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(rota, env, spec_text(review=True, lane="C"))
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "review_pass")
    assert_error(
        rota("review", TASK, "--by", "codex", unchecked=True), USAGE, "refused"
    )
    assert state_of(env) is TaskState.JUDGING


@pytest.mark.usefixtures("target")
def test_codex_review_without_the_hub_runs_nothing(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_codex_reviewing(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "review_pass")
    monkeypatch.delenv("ROTA_HUB")
    assert_error(rota("review", TASK, "--by", "codex", unchecked=True), USAGE, "usage")
    assert state_of(env) is TaskState.REVIEWING
    assert not (env.paths.logs / "review").exists()
    assert not (env.paths.reviews / f"{TASK}.diff").exists()


@pytest.mark.usefixtures("target")
def test_review_save_without_the_hub_saves_nothing(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The safety paths come from the hub, so the coverage check cannot be skipped."""
    make_reviewing(rota, env)
    monkeypatch.delenv("ROTA_HUB")
    result = rota("review", "save", TASK, stdin=review_text(), unchecked=True)
    assert_error(result, USAGE, "usage")
    assert state_of(env) is TaskState.REVIEWING
    assert not env.paths.review_path(TASK).exists()


@pytest.mark.usefixtures("target")
def test_codex_review_refuses_a_task_of_another_session_target(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_codex_reviewing(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "review_pass")
    monkeypatch.setenv("ROTA_TARGET", "other")
    assert_error(
        rota("review", TASK, "--by", "codex", unchecked=True), USAGE, "refused"
    )
    assert state_of(env) is TaskState.REVIEWING


# retry and resume


@pytest.mark.usefixtures("target")
def test_retry_starts_the_second_attempt_from_the_test_commit(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = prepare(rota, env)
    test_sha = commit_tests(worktree)
    assert rota("dispatch", TASK)[0] == 0
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "report_missing")
    assert rota("run", TASK)[0] == 20
    assert (worktree / CHANGED).exists()

    code, data = rota("retry", TASK)
    assert code == 0, data
    assert data == {
        "ok": True,
        "task_id": TASK,
        "state": "reserved",
        "waiting_for": [],
    }
    assert git(worktree, "rev-parse", "HEAD") == test_sha
    assert not (worktree / CHANGED).exists()
    status = rota("status")[1]
    assert status["tasks"][0]["attempt"] == 2


@pytest.mark.usefixtures("target")
def test_retry_refuses_a_task_that_cannot_retry(rota: Call, env: Env) -> None:
    prepare(rota, env)
    assert_error(rota("retry", TASK), USAGE, "refused")


@pytest.fixture
def blocked(rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch) -> Path:
    worktree = reserve(rota, env)
    with monkeypatch.context() as patch:
        patch.setenv("ROTA_FAKE_SCENARIO", "blocked")
        assert rota("run", TASK)[0] == 30
    write(worktree / "src" / "partial.py")
    return worktree


@pytest.mark.usefixtures("target")
def test_resume_resets_by_default(rota: Call, blocked: Path) -> None:
    code, data = rota("resume", TASK)
    assert code == 0, data
    assert data == {
        "ok": True,
        "task_id": TASK,
        "state": "reserved",
        "waiting_for": [],
    }
    assert not (blocked / "src" / "partial.py").exists()
    assert rota("status")[1]["tasks"][0]["attempt"] == 1


@pytest.mark.usefixtures("target")
def test_resume_with_keep_leaves_the_worktree_alone(rota: Call, blocked: Path) -> None:
    code, data = rota("resume", TASK, "--keep")
    assert code == 0, data
    assert (blocked / "src" / "partial.py").exists()


@pytest.mark.usefixtures("target")
def test_resume_refuses_a_task_that_is_not_stopped(rota: Call, env: Env) -> None:
    prepare(rota, env)
    assert_error(rota("resume", TASK), USAGE, "refused")


# pr


@pytest.fixture
def pr_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []
    report = PullRequestReport(state=TaskState.PR_OPEN, pr_url=URL)

    def fake(conn: object, spec: object, target: object, **kwargs: object) -> object:
        calls.append({"spec": spec, "target": target, **kwargs})
        return calls_report[0]

    calls_report = [report]
    monkeypatch.setattr(prflow, "open_pull_request", fake)
    calls.append({"report": calls_report})
    return calls


@pytest.mark.usefixtures("target")
def test_pr_passes_the_paths_and_the_token(
    rota: Call, env: Env, pr_calls: list[dict[str, object]]
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    code, data = rota("pr", TASK)
    assert code == 0, data
    assert data == {
        "ok": True,
        "task_id": TASK,
        "state": "pr_open",
        "pr_url": URL,
        "conflicts": [],
        "detail": None,
        "user_check": False,
        "adopted": False,
        "head_sha": None,
    }
    call = pr_calls[1]
    assert call["spec"].id == TASK
    assert call["target"].name == TARGET
    assert call["token"] == TOKEN
    assert call["review_path"] == env.paths.review_path(TASK)
    assert call["triage_path"] == env.paths.triage_path(TASK)
    assert Path(call["log_path"]).parent == env.paths.logs
    assert call["home"] == env.home
    assert call["rota_home"] == env.rota_home
    assert call["resolution"] is None


@pytest.mark.usefixtures("target")
def test_pr_passes_the_resolution(
    rota: Call, env: Env, pr_calls: list[dict[str, object]]
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    assert rota("pr", TASK, "--resolution", "Kept both changes.")[0] == 0
    assert pr_calls[1]["resolution"] == "Kept both changes."


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    "report",
    [
        PullRequestReport(state=TaskState.CONFLICT, conflicts=("src/app.py",)),
        PullRequestReport(state=TaskState.JUDGING, detail="G2 failed"),
    ],
)
def test_pr_exits_20_when_no_pull_request_opened(
    rota: Call,
    env: Env,
    pr_calls: list[dict[str, object]],
    report: PullRequestReport,
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    pr_calls[0]["report"][0] = report
    code, data = rota("pr", TASK)
    assert code == 20
    assert data["ok"] is True
    assert data["state"] == report.state.value
    assert data["conflicts"] == list(report.conflicts)
    assert data["detail"] == report.detail


@pytest.mark.usefixtures("target")
def test_pr_flow_refusal_is_refused(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_ready(rota, env)
    add_token_script(env)

    def failed(*args: object, **kwargs: object) -> None:
        raise PullRequestFlowError("Repository needs label: review-overridden")

    monkeypatch.setattr(prflow, "open_pull_request", failed)
    assert_error(rota("pr", TASK), USAGE, "refused")


@pytest.mark.usefixtures("target")
def test_a_lease_rejection_is_refused_and_named(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_ready(rota, env)
    add_token_script(env)

    def failed(*args: object, **kwargs: object) -> None:
        raise LeaseRejectedError(f"Remote branch moved: task/{TASK}")

    monkeypatch.setattr(prflow, "open_pull_request", failed)
    result = rota("pr", TASK)
    assert_error(result, USAGE, "refused")
    assert f"task/{TASK}" in str(result[1]["message"])
    assert TOKEN not in json.dumps(result[1])


@pytest.mark.usefixtures("target")
def test_another_push_failure_stays_internal(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_ready(rota, env)
    add_token_script(env)

    def failed(*args: object, **kwargs: object) -> None:
        raise GitError("push failed")

    monkeypatch.setattr(prflow, "open_pull_request", failed)
    assert_error(rota("pr", TASK), INTERNAL, "internal")


@pytest.mark.usefixtures("target")
def test_a_github_failure_is_internal_and_hides_the_token(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_ready(rota, env)
    add_token_script(env)

    def failed(*args: object, **kwargs: object) -> None:
        raise GitHubError("gh failed")

    monkeypatch.setattr(prflow, "open_pull_request", failed)
    result = rota("pr", TASK)
    assert_error(result, INTERNAL, "internal")
    assert TOKEN not in json.dumps(result[1])


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("error", "code", "kind"),
    [
        (GitHubError, INTERNAL, "internal"),
        (GitError, INTERNAL, "internal"),
        (RuntimeError, INTERNAL, "internal"),
        (PullRequestFlowError, USAGE, "refused"),
    ],
)
def test_a_token_inside_an_exception_message_is_removed(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
    code: int,
    kind: str,
) -> None:
    make_ready(rota, env)
    add_token_script(env)

    def failed(*args: object, **kwargs: object) -> None:
        raise error(f"bad {TOKEN} here")

    monkeypatch.setattr(prflow, "open_pull_request", failed)
    result = rota("pr", TASK)
    assert_error(result, code, kind)
    assert TOKEN not in json.dumps(result[1])
    assert "bad [REDACTED] here" in str(result[1]["message"])


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("output", "code"),
    [("printed-by-a-failing-script", 1), ("", 0)],
)
def test_a_bad_token_script_is_internal_and_prints_nothing_of_it(
    rota: Call,
    env: Env,
    pr_calls: list[dict[str, object]],
    output: str,
    code: int,
) -> None:
    make_ready(rota, env)
    add_token_script(env, output=output, code=code)
    result = rota("pr", TASK)
    assert_error(result, INTERNAL, "internal")
    text = json.dumps(result[1])
    assert "stderr-secret" not in text
    assert output == "" or output not in text
    assert len(pr_calls) == 1


@pytest.mark.usefixtures("target")
def test_a_missing_token_script_is_internal(
    rota: Call, env: Env, pr_calls: list[dict[str, object]]
) -> None:
    make_ready(rota, env)
    assert_error(rota("pr", TASK), INTERNAL, "internal")
    assert len(pr_calls) == 1


def test_the_token_is_not_taken_from_the_environment(
    rota: Call, env: Env, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert rota(*add_args(repo))[0] == 0
    insert(env, pr_url=URL)
    monkeypatch.setenv("GH_TOKEN", "from-the-environment")
    assert_error(rota("close", TASK), INTERNAL, "internal")


# update


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("report", "code", "gates"),
    [
        (
            UpdateReport(
                state=TaskState.PR_OPEN,
                gates=GateReport(
                    passed=True,
                    gates={"G1": GateStatus.PASSED},
                    log_path="log",
                ),
            ),
            0,
            {
                "passed": True,
                "gates": {"G1": "passed"},
                "failed_gate": None,
                "detail": None,
                "log_path": "log",
                "safety_paths_changed": [],
                "suite": None,
            },
        ),
        (
            UpdateReport(
                state=TaskState.PR_OPEN,
                gates=GateReport(
                    passed=False,
                    gates={"G1": GateStatus.FAILED},
                    failed_gate="G1",
                    detail="scope",
                    log_path="log",
                ),
            ),
            20,
            {
                "passed": False,
                "gates": {"G1": "failed"},
                "failed_gate": "G1",
                "detail": "scope",
                "log_path": "log",
                "safety_paths_changed": [],
                "suite": None,
            },
        ),
        (UpdateReport(state=TaskState.CONFLICT, conflicts=("a.py",)), 20, None),
    ],
)
def test_update_reports_the_check_and_exits_by_it(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    report: UpdateReport,
    code: int,
    gates: object,
) -> None:
    prepare(rota, env)
    add_token_script(env)
    calls: list[dict[str, object]] = []

    def fake(conn: object, spec: object, target: object, **kwargs: object) -> object:
        calls.append({"spec": spec, "target": target, **kwargs})
        return report

    monkeypatch.setattr(prflow, "update_pull_request", fake)
    result = rota("update", TASK, unchecked=True)
    assert result[0] == code, result
    assert result[1] == {
        "ok": True,
        "task_id": TASK,
        "state": report.state.value,
        "conflicts": list(report.conflicts),
        "gates": gates,
        "pushed_sha": report.pushed_sha,
    }
    assert calls[0]["spec"].id == TASK
    assert calls[0]["token"] == TOKEN
    assert Path(calls[0]["log_path"]).parent == env.paths.logs
    assert calls[0]["home"] == env.home
    assert calls[0]["rota_home"] == env.rota_home


# close and discard


def merged_status(state: str = "MERGED") -> Callable[..., PullRequestStatus]:
    def status(*, url: str, token: str) -> PullRequestStatus:
        assert url == URL
        assert token == TOKEN
        return PullRequestStatus(
            state=state,
            merged=state == "MERGED",
            merged_at=None,
            mergeable="UNKNOWN",
        )

    return status


@pytest.mark.usefixtures("target")
def test_close_closes_a_merged_task(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    monkeypatch.setattr(github, "pull_request_status", merged_status())
    code, data = rota("close", TASK)
    assert code == 0, data
    assert data == {"ok": True, "task_id": TASK, "state": "closed"}
    assert state_of(env) is TaskState.CLOSED


@pytest.mark.usefixtures("target")
def test_close_refuses_an_unmerged_pull_request(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    monkeypatch.setattr(github, "pull_request_status", merged_status("OPEN"))
    assert_error(rota("close", TASK), USAGE, "refused")
    assert state_of(env) is TaskState.PR_OPEN


@pytest.mark.usefixtures("target")
def test_discard_without_a_pull_request_issues_no_token(rota: Call, env: Env) -> None:
    worktree = prepare(rota, env)
    add_token_script(env)
    code, data = rota("discard", TASK)
    assert code == 0, data
    assert data == {"ok": True, "task_id": TASK, "state": "discarded"}
    assert not worktree.exists()
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("target")
def test_discard_with_a_pull_request_checks_it_with_a_token(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    monkeypatch.setattr(github, "pull_request_status", merged_status("CLOSED"))
    assert rota("discard", TASK)[0] == 0
    assert state_of(env) is TaskState.DISCARDED


@pytest.mark.usefixtures("target")
def test_discard_refuses_an_open_pull_request(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    monkeypatch.setattr(github, "pull_request_status", merged_status("OPEN"))
    assert_error(rota("discard", TASK), USAGE, "refused")
    assert state_of(env) is TaskState.PR_OPEN


# next


@pytest.mark.usefixtures("target")
def test_next_reserves_a_queued_task_when_its_lock_clears(rota: Call, env: Env) -> None:
    commit_tests(prepare(rota, env))
    assert rota("dispatch", TASK)[1]["state"] == "reserved"
    commit_tests(prepare(rota, env, spec_text("feat-y")))
    assert rota("dispatch", "feat-y")[1]["waiting_for"] == [f"lock:{TASK}"]

    assert rota("discard", TASK)[0] == 0
    code, data = rota("next")
    assert code == 0, data
    assert data == {
        "ok": True,
        "reserved": ["feat-y"],
        "newly_blocked": [],
        "blocked_chains": [],
        "paused": [],
    }
    assert state_of(env, "feat-y") is TaskState.RESERVED


@pytest.mark.usefixtures("target")
def test_next_reports_blocked_tasks_with_their_causes(rota: Call, env: Env) -> None:
    prepare(rota, env)
    text = spec_text("feat-y", depends_on=(TASK,))
    commit_tests(prepare(rota, env, text))
    assert rota("dispatch", "feat-y")[1]["state"] == "queued"
    assert rota("discard", TASK)[0] == 0

    code, data = rota("next")
    assert code == 0, data
    assert data["reserved"] == []
    assert data["newly_blocked"] == ["feat-y"]
    assert data["blocked_chains"] == [
        {"task_id": "feat-y", "state": "blocked", "causes": [TASK]}
    ]


def set_pushed_sha(env: Env, sha: str, task_id: str = TASK) -> None:
    conn = connect(env)
    try:
        store.update_task(conn, task_id, pushed_sha=sha, at="2026-01-02T00:00:00+00:00")
    finally:
        conn.close()


def add_blocked_chain(env: Env, target: str, prefix: str) -> None:
    paths = config.ensure_target(env.rota_home, target, "owner/sample")
    cause, waiting = f"{prefix}-cause", f"{prefix}-waiting"
    insert(env, cause, TaskState.DISCARDED, target=target)
    insert(env, waiting, TaskState.QUEUED, target=target, depends_on=(cause,))
    write(
        paths.tasks / f"{waiting}.md",
        spec_text(waiting, target=target, depends_on=(cause,)),
    )


def test_next_and_status_show_only_the_session_target(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_blocked_chain(env, TARGET, "mine")
    add_blocked_chain(env, "other", "theirs")
    monkeypatch.setenv("ROTA_TARGET", TARGET)

    code, data = rota("next")
    assert code == 0, data
    assert data["newly_blocked"] == ["mine-waiting"]
    assert [item["task_id"] for item in data["blocked_chains"]] == ["mine-waiting"]

    code, data = rota("status")
    assert code == 0, data
    assert {item["id"] for item in data["tasks"]} == {"mine-cause", "mine-waiting"}
    assert [item["task_id"] for item in data["blocked_chains"]] == ["mine-waiting"]


def test_next_and_status_without_a_session_target_show_all(
    rota: Call, env: Env
) -> None:
    add_blocked_chain(env, TARGET, "mine")
    add_blocked_chain(env, "other", "theirs")
    data = rota("next")[1]
    assert sorted(data["newly_blocked"]) == ["mine-waiting", "theirs-waiting"]
    data = rota("status")[1]
    assert len(data["tasks"]) == 4
    assert len(data["blocked_chains"]) == 2


# status


def test_status_on_a_new_home_is_empty(rota: Call) -> None:
    assert rota("status") == (
        0,
        {
            "ok": True,
            "schema_version": 1,
            "tasks": [],
            "blocked_chains": [],
            "paused": [],
            "doctor": {"last_at": None, "stale": True},
        },
    )


def test_status_lists_each_task(rota: Call, env: Env) -> None:
    insert(env, pr_url=URL)
    code, data = rota("status")
    assert code == 0
    elapsed = data["tasks"][0]["elapsed_sec"]
    assert isinstance(elapsed, int) and elapsed > 0
    assert data["tasks"] == [
        {
            "id": TASK,
            "target": TARGET,
            "title": TITLE,
            "state": "pr_open",
            "grade": "L2",
            "lane": "B",
            "attempt": 0,
            "pr_url": URL,
            "elapsed_sec": elapsed,
            "head_sha": None,
        }
    ]


def test_status_human_prints_tasks_and_blocked_chains(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    add_blocked_chain(env, TARGET, "mine")
    assert main(["next"]) == 0
    capsys.readouterr()
    assert main(["status", "--human"]) == 0
    out = capsys.readouterr().out
    assert "mine-waiting" in out
    assert "blocked" in out
    assert "mine-cause" in out
    with pytest.raises(json.JSONDecodeError):
        json.loads(out)


def test_status_human_shows_elapsed_and_head(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    insert(env)
    set_pushed_sha(env, "318f3dd" + "0" * 33)
    record_doctor_run(env, datetime.now(UTC))
    assert main(["status", "--human"]) == 0
    assert re.fullmatch(
        rf"{TASK} pr_open \d+h \d\dm 318f3dd\n", capsys.readouterr().out
    )


def test_status_gives_the_full_head(rota: Call, env: Env) -> None:
    insert(env)
    sha = "318f3dd" + "0" * 33
    set_pushed_sha(env, sha)
    assert rota("status")[1]["tasks"][0]["head_sha"] == sha


def fake_status(
    tasks: list[str], chains: list[tuple[str, list[str]]], secret: str | None
) -> Callable[[object, list[str]], tuple[int, dict[str, object]]]:
    """Replace _execute: status issues no token, so this is the only way to get one."""

    def execute(_args: object, secrets: list[str]) -> tuple[int, dict[str, object]]:
        if secret is not None:
            secrets.append(secret)
        return 0, {
            "lines": [
                *(f"{item} ready" for item in tasks),
                *(f"{item} blocked: {', '.join(causes)}" for item, causes in chains),
            ]
        }

    return execute


@pytest.mark.parametrize("secret", [TOKEN, 'ab"cd\\ef'], ids=["plain", "quoted"])
@pytest.mark.parametrize("escape", [False, True], ids=["raw", "json-escaped"])
def test_status_human_removes_an_issued_token_from_every_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    secret: str,
    escape: bool,
) -> None:
    shown = json.dumps(secret, ensure_ascii=False)[1:-1] if escape else secret
    monkeypatch.setattr(
        "rota.cli._execute",
        fake_status(
            [f"task-{shown}"], [(f"chain-{shown}", [f"cause-{shown}", "other"])], secret
        ),
    )
    assert main(["status", "--human"]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "task-[REDACTED] ready\nchain-[REDACTED] blocked: cause-[REDACTED], other\n"
    )
    assert captured.err == ""


def test_status_human_keeps_its_format_without_a_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "rota.cli._execute",
        fake_status(["one", "two"], [("three", ["four", "five"])], None),
    )
    assert main(["status", "--human"]) == 0
    assert (
        capsys.readouterr().out == "one ready\ntwo ready\nthree blocked: four, five\n"
    )


def test_status_human_prints_nothing_for_no_tasks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("rota.cli._execute", fake_status([], [], TOKEN))
    assert main(["status", "--human"]) == 0
    assert capsys.readouterr().out == ""


# Token removal from all output


def main_without_escape(args: list[str]) -> int:
    """Fail one test, instead of letting an interrupt stop the pytest session."""
    try:
        return main(args)
    except BaseException as exc:
        pytest.fail(f"main let {type(exc).__name__} escape", pytrace=False)


def fake_pull_request(
    monkeypatch: pytest.MonkeyPatch, report: PullRequestReport
) -> None:
    def fake(conn: object, spec: object, target: object, **kwargs: object) -> object:
        return report

    monkeypatch.setattr(prflow, "open_pull_request", fake)


@pytest.mark.usefixtures("target")
def test_a_token_in_success_fields_is_removed(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    fake_pull_request(
        monkeypatch,
        PullRequestReport(
            state=TaskState.PR_OPEN, pr_url=f"{URL}?t={TOKEN}", detail=f"used {TOKEN}"
        ),
    )
    code, data = rota("pr", TASK)
    assert code == 0, data
    assert TOKEN not in json.dumps(data)
    assert data["pr_url"] == f"{URL}?t=[REDACTED]"
    assert data["detail"] == "used [REDACTED]"


@pytest.mark.usefixtures("target")
def test_a_token_in_nested_fields_is_removed(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare(rota, env)
    add_token_script(env)
    report = UpdateReport(
        state=TaskState.PR_OPEN,
        conflicts=(f"src/{TOKEN}.py",),
        gates=GateReport(
            passed=False,
            gates={"G1": GateStatus.FAILED},
            failed_gate="G1",
            detail=f"scope {TOKEN}",
            log_path="log",
        ),
    )

    def fake(conn: object, spec: object, target: object, **kwargs: object) -> object:
        return report

    monkeypatch.setattr(prflow, "update_pull_request", fake)
    code, data = rota("update", TASK, unchecked=True)
    assert code == 20
    assert TOKEN not in json.dumps(data)
    assert data["conflicts"] == ["src/[REDACTED].py"]
    assert data["gates"]["detail"] == "scope [REDACTED]"


@pytest.mark.usefixtures("target")
def test_a_token_needing_json_escapes_is_removed(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_ready(rota, env)
    secret = 'ab"cd'
    add_token_script(env, output=secret)
    fake_pull_request(
        monkeypatch,
        PullRequestReport(state=TaskState.PR_OPEN, pr_url=URL, detail=f"used {secret}"),
    )
    assert main(["pr", TASK]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["detail"] == "used [REDACTED]"
    assert 'ab\\"cd' not in out


def interrupted() -> BaseException:
    return KeyboardInterrupt(f"bad {TOKEN} here")


def exit_with_token() -> BaseException:
    return SystemExit(f"bad {TOKEN} here")


def interrupted_after_error() -> BaseException:
    error = KeyboardInterrupt("stopped")
    error.__cause__ = RuntimeError(f"bad {TOKEN} here")
    return error


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    "make_error", [interrupted, exit_with_token, interrupted_after_error]
)
def test_a_token_in_a_traceback_is_removed(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    make_error: Callable[[], BaseException],
) -> None:
    make_ready(rota, env)
    add_token_script(env)

    def failed(*args: object, **kwargs: object) -> None:
        raise make_error()

    monkeypatch.setattr(prflow, "open_pull_request", failed)
    capsys.readouterr()
    assert main_without_escape(["pr", TASK]) == INTERNAL
    captured = capsys.readouterr()
    assert captured.out.count("\n") == 1
    assert json.loads(captured.out)["error"] == "internal"
    assert TOKEN not in captured.out
    assert "Traceback" in captured.err
    assert "[REDACTED]" in captured.err
    assert TOKEN not in captured.err


@pytest.mark.usefixtures("target")
def test_a_failure_while_writing_the_output_hides_the_token(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    fake_pull_request(
        monkeypatch, PullRequestReport(state=TaskState.PR_OPEN, pr_url=URL)
    )
    dumps = json.dumps
    calls = []

    def failing_once(*args: object, **kwargs: object) -> str:
        calls.append(args)
        if len(calls) == 1:
            raise ValueError(f"bad {TOKEN} here")
        return dumps(*args, **kwargs)

    monkeypatch.setattr(json, "dumps", failing_once)
    capsys.readouterr()
    code = main(["pr", TASK])
    monkeypatch.setattr(json, "dumps", dumps)
    captured = capsys.readouterr()
    assert code == INTERNAL
    assert json.loads(captured.out)["error"] == "internal"
    assert TOKEN not in captured.out
    assert TOKEN not in captured.err


def test_an_interrupt_without_a_token_is_also_one_json_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failed(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(store, "list_tasks", failed)
    assert main_without_escape(["status"]) == INTERNAL
    captured = capsys.readouterr()
    assert captured.out.count("\n") == 1
    assert json.loads(captured.out)["error"] == "internal"
    assert "KeyboardInterrupt" in captured.err


@pytest.mark.usefixtures("target")
def test_output_without_a_token_is_unchanged(rota: Call, env: Env) -> None:
    worktree = prepare(rota, env)
    code, data = rota("status")
    assert code == 0
    assert data["tasks"][0]["title"] == TITLE
    assert "REDACTED" not in json.dumps(data)
    assert worktree.is_dir()


INSTALLED_ROTA = Path(sys.executable).parent / "rota"


def test_version_prints_the_package_metadata_version() -> None:
    done = subprocess.run(
        [str(INSTALLED_ROTA), "--version"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == f"rota {importlib.metadata.version('rota')}\n"
    assert done.stderr == ""


def test_help_lists_the_version_option() -> None:
    done = subprocess.run(
        [str(INSTALLED_ROTA), "--help"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert "--version" in done.stdout


def test_the_declared_versions_agree() -> None:
    project = tomllib.loads((HUB_SOURCE / "pyproject.toml").read_text("utf-8"))
    lock = tomllib.loads((HUB_SOURCE / "uv.lock").read_text("utf-8"))
    locked = [p["version"] for p in lock["package"] if p["name"] == "rota"]
    assert locked == [project["project"]["version"]]
    assert importlib.metadata.version("rota") == project["project"]["version"]


def missing_metadata(name: str) -> str:
    raise importlib.metadata.PackageNotFoundError(name)


@pytest.mark.usefixtures("env")
def test_other_commands_do_not_need_the_package_metadata(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", missing_metadata)
    code, data = rota("status")
    assert code == 0, data


@pytest.mark.usefixtures("env")
def test_version_without_metadata_is_an_internal_error(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", missing_metadata)
    assert_error(rota("--version"), INTERNAL, "internal")


# rota wait --merged


class WaitTime:
    """Time that only sleeping moves, for the real waiter behind the CLI."""

    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def fast_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the real waiter through the CLI without real sleeping."""
    moment = WaitTime()
    monkeypatch.setattr(
        waiter,
        "wait_for_merge",
        functools.partial(
            waiter.wait_for_merge, sleep=moment.sleep, clock=moment.clock
        ),
    )


def token_call_count(env: Env) -> int:
    if not env.token_calls.exists():
        return 0
    return len(env.token_calls.read_text(encoding="utf-8").splitlines())


WAIT_SHA = "d0f05422f4b72ff9df4d76762e42a42060a501f4"
MERGED_AT = "2026-01-01T00:00:00Z"


def pr_review(
    state: str = "OPEN",
    *,
    labels: tuple[str, ...] = (),
    events: tuple[LabelEvent, ...] = (),
    checks: dict[str, CheckResult] | None = None,
) -> ReviewState:
    return ReviewState(
        state=state,
        merged=state == "MERGED",
        merged_at=MERGED_AT if state == "MERGED" else None,
        head_sha=WAIT_SHA,
        labels=labels,
        events=events,
        checks={"ci": CheckResult.PASSED} if checks is None else checks,
    )


class FakeReview:
    """Stands in for the GitHub reads and label calls of rota wait."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.states: list[ReviewState] = []
        self.repeat: ReviewState | None = None
        self.rules = RequiredChecks(names=("ci",), strict=True)
        self.comparison = Comparison(
            behind_by=0, files=("src/app.py",), truncated=False
        )
        self.error: Exception | None = None
        self.labels: list[tuple[str, str]] = []
        monkeypatch.setattr(github, "review_state", self.review_state)
        monkeypatch.setattr(github, "check_rules", self.check_rules)
        monkeypatch.setattr(github, "compare", self.compare)
        monkeypatch.setattr(github, "add_label", self.add_label)
        monkeypatch.setattr(github, "remove_label", self.remove_label)

        def unexpected(**options: object) -> None:
            pytest.fail("rota wait must not call pull_request_status")

        monkeypatch.setattr(github, "pull_request_status", unexpected)

    def review_state(self, *, url: str, token: str) -> ReviewState:
        assert url == URL
        assert token == TOKEN
        if self.error is not None:
            raise self.error
        if self.states:
            return self.states.pop(0)
        assert self.repeat is not None, "More checks than the test expected"
        return self.repeat

    def check_rules(self, *, github: str, branch: str, token: str) -> RequiredChecks:
        assert (github, branch, token) == ("owner/sample", "main", TOKEN)
        return self.rules

    def compare(self, *, github: str, base: str, head: str, token: str) -> Comparison:
        assert (github, base, head, token) == ("owner/sample", "main", WAIT_SHA, TOKEN)
        return self.comparison

    def add_label(self, *, url: str, name: str, token: str) -> None:
        assert (url, token) == (URL, TOKEN)
        self.labels.append(("add", name))

    def remove_label(self, *, url: str, name: str, token: str) -> None:
        assert (url, token) == (URL, TOKEN)
        self.labels.append(("remove", name))


@pytest.fixture
def reviews(monkeypatch: pytest.MonkeyPatch) -> FakeReview:
    return FakeReview(monkeypatch)


def wait_output(**values: object) -> dict[str, object]:
    output: dict[str, object] = {
        "ok": True,
        "task_id": TASK,
        "state": "pr_open",
        "pr_url": URL,
        "pr_state": "MERGED",
        "merged": True,
        "merged_at": MERGED_AT,
        "checks": 1,
        "outcome": "merged",
        "review_label": None,
        "failed_checks": [],
        "notified": [],
    }
    output.update(values)
    return output


@pytest.mark.usefixtures("target")
def test_wait_exits_0_on_a_merge(rota: Call, env: Env, reviews: FakeReview) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    reviews.states = [pr_review("MERGED", labels=("verify-light",))]
    code, data = rota("wait", TASK, "--merged")
    assert code == 0, data
    assert data == wait_output(review_label="verify-light")
    assert token_call_count(env) == 1
    assert state_of(env) is TaskState.PR_OPEN


@pytest.mark.usefixtures("target")
def test_wait_exits_50_on_a_close_without_a_merge(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    reviews.states = [pr_review("CLOSED")]
    code, data = rota("wait", TASK, "--merged")
    assert code == 50, data
    assert data == wait_output(
        pr_state="CLOSED", merged=False, merged_at=None, outcome="closed"
    )
    assert state_of(env) is TaskState.PR_OPEN


@pytest.mark.usefixtures("target", "fast_wait")
def test_wait_exits_60_at_the_limit_and_the_same_command_can_wait_again(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    reviews.repeat = pr_review(checks={})
    code, data = rota("wait", TASK, "--merged", "--max-wait", "1")
    assert code == 60, data
    assert data == wait_output(
        pr_state="OPEN", merged=False, merged_at=None, checks=2, outcome="limit"
    )
    assert token_call_count(env) == 1
    assert state_of(env) is TaskState.PR_OPEN

    reviews.repeat = pr_review("MERGED")
    code, data = rota("wait", TASK, "--merged", "--max-wait", "1")
    assert code == 0, data
    assert data["merged"] is True


@pytest.mark.usefixtures("target")
def test_wait_exits_61_on_a_failed_required_check(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    reviews.states = [pr_review(checks={"ci": CheckResult.FAILED})]
    code, data = rota("wait", TASK, "--merged")
    assert code == 61, data
    assert data == wait_output(
        pr_state="OPEN",
        merged=False,
        merged_at=None,
        outcome="checks_failed",
        failed_checks=["ci"],
    )
    assert reviews.labels == []


@pytest.mark.usefixtures("target")
def test_wait_exits_62_on_the_first_changes_requested(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    at = datetime(2026, 11, 17, tzinfo=UTC)
    reviews.states = [
        pr_review(
            labels=("changes-requested",),
            events=(LabelEvent(name="changes-requested", added=True, at=at),),
        )
    ]
    code, data = rota("wait", TASK, "--merged")
    assert code == 62, data
    assert data["outcome"] == "changes_requested"
    assert reviews.labels == []


@pytest.mark.usefixtures("target")
def test_wait_exits_63_when_the_head_is_behind_a_strict_branch(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    reviews.states = [pr_review()]
    reviews.comparison = Comparison(behind_by=1, files=("src/app.py",), truncated=False)
    code, data = rota("wait", TASK, "--merged")
    assert code == 63, data
    assert data["outcome"] == "behind"
    assert reviews.labels == []


@pytest.mark.usefixtures("target", "fast_wait")
def test_wait_adds_the_review_label_of_the_task(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    reviews.states = [pr_review(), pr_review("MERGED", labels=("verify-light",))]
    code, data = rota("wait", TASK, "--merged")
    assert code == 0, data
    assert data == wait_output(review_label="verify-light", checks=2)
    assert reviews.labels == [("add", "verify-light")]


@pytest.mark.usefixtures("target")
def test_wait_refuses_a_branch_without_required_checks(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    reviews.states = [pr_review()]
    reviews.rules = RequiredChecks(names=(), strict=True)
    assert_error(rota("wait", TASK, "--merged"), USAGE, "refused")
    assert reviews.labels == []


@pytest.mark.usefixtures("target", "fast_wait")
def test_wait_notifies_needs_user_once_for_the_task(
    rota: Call, env: Env, reviews: FakeReview, sent: list[dict[str, object]]
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    waiting = pr_review(labels=("needs-user",))
    reviews.states = [waiting, waiting, pr_review("MERGED")]
    code, data = rota("wait", TASK, "--merged")
    assert code == 0, data
    assert data["notified"] == ["user_wait"]
    assert len(sent) == 1
    assert_notified(sent[0], env, "user_wait")
    assert sent[0]["dedup"] is True


@pytest.mark.usefixtures("target", "fast_wait")
def test_a_failed_notification_does_not_change_the_wait(
    rota: Call,
    env: Env,
    reviews: FakeReview,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)

    def failed(event: str, **kwargs: object) -> notify.Outcome:
        raise RuntimeError(f"cannot send with {TOKEN}")

    monkeypatch.setattr(notify, "send", failed)
    waiting = pr_review(labels=("needs-user",))
    reviews.states = [waiting, pr_review("MERGED")]
    code, data = rota("wait", TASK, "--merged")
    assert code == 0, data
    assert data["notified"] == ["user_wait"]
    assert TOKEN not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("merged", 0),
        ("closed", 50),
        ("limit", 60),
        ("checks_failed", 61),
        ("changes_requested", 62),
        ("behind", 63),
    ],
)
@pytest.mark.usefixtures("target")
def test_wait_exits_by_the_outcome(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    code: int,
) -> None:
    insert(env, pr_url=URL)

    def fake(
        conn: sqlite3.Connection, task_id: str, **kwargs: object
    ) -> waiter.MergeWaitReport:
        return waiter.MergeWaitReport(
            task_id=task_id,
            state=TaskState.PR_OPEN,
            pr_url=URL,
            pr_state="OPEN",
            merged=False,
            merged_at=None,
            checks=1,
            outcome=waiter.Outcome(outcome),
            review_label="verify-deep",
            failed_checks=("ci",),
            notified=("user_wait",),
        )

    monkeypatch.setattr(waiter, "wait_for_merge", fake)
    result = rota("wait", TASK, "--merged")
    assert result[0] == code, result
    assert result[1] == wait_output(
        pr_state="OPEN",
        merged=False,
        merged_at=None,
        outcome=outcome,
        review_label="verify-deep",
        failed_checks=["ci"],
        notified=["user_wait"],
    )


@pytest.mark.parametrize(
    ("options", "interval", "limit"),
    [
        ((), 60, 720),
        (("--interval", "5"), 5, 720),
        (("--max-wait", "7"), 60, 7),
        (("--interval", "5", "--max-wait", "7"), 5, 7),
    ],
)
@pytest.mark.usefixtures("target")
def test_wait_passes_its_options_and_the_target_to_the_waiter(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    sent: list[dict[str, object]],
    options: tuple[str, ...],
    interval: int,
    limit: int,
) -> None:
    insert(env, pr_url=URL)
    seen: dict[str, object] = {}

    def fake(
        conn: sqlite3.Connection, task_id: str, **kwargs: object
    ) -> waiter.MergeWaitReport:
        seen.update(kwargs, task_id=task_id)
        return waiter.MergeWaitReport(
            task_id=task_id,
            state=TaskState.PR_OPEN,
            pr_url=URL,
            pr_state="MERGED",
            merged=True,
            merged_at=None,
            checks=1,
            outcome=waiter.Outcome.MERGED,
            review_label=None,
            failed_checks=(),
            notified=(),
        )

    monkeypatch.setattr(waiter, "wait_for_merge", fake)
    code, data = rota("wait", TASK, "--merged", *options)
    assert code == 0, data
    assert seen["task_id"] == TASK
    assert seen["interval_sec"] == interval
    assert seen["max_wait_min"] == limit
    target = seen["target"]
    assert isinstance(target, config.Target)
    assert (target.name, target.github, target.default_branch) == (
        TARGET,
        "owner/sample",
        "main",
    )
    assert callable(seen["token"])
    # Nothing is issued until the waiter asks for a token.
    assert token_call_count(env) == 0
    notify_event = seen["notify"]
    assert callable(notify_event)
    notify_event("review_stalled")
    assert len(sent) == 1
    assert_notified(sent[0], env, "review_stalled")


def test_wait_without_merged_is_a_usage_error(rota: Call, env: Env) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    assert_error(rota("wait", TASK), USAGE, "usage")
    assert not env.token_calls.exists()


def test_wait_without_merged_is_a_usage_error_even_for_an_unknown_task(
    rota: Call,
) -> None:
    assert_error(rota("wait", "no-such-task"), USAGE, "usage")


@pytest.mark.parametrize("flag", ["--interval", "--max-wait"])
@pytest.mark.parametrize("value", ["0", "-1", "1.5", "abc", ""])
def test_wait_refuses_a_bad_number(rota: Call, env: Env, flag: str, value: str) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    assert_error(rota("wait", TASK, "--merged", flag, value), USAGE, "usage")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("target")
def test_wait_refuses_a_task_in_another_state(rota: Call, env: Env) -> None:
    insert(env, state=TaskState.READY, pr_url=URL)
    add_token_script(env)
    assert_error(rota("wait", TASK, "--merged"), USAGE, "refused")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("target")
def test_wait_refuses_a_task_without_a_pull_request(rota: Call, env: Env) -> None:
    insert(env)
    add_token_script(env)
    assert_error(rota("wait", TASK, "--merged"), USAGE, "refused")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("target")
def test_wait_refuses_an_unknown_task_before_a_token_is_issued(
    rota: Call, env: Env
) -> None:
    add_token_script(env)
    assert_error(rota("wait", "no-such-task", "--merged"), USAGE, "refused")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("target")
def test_wait_refuses_a_task_of_another_session_target(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    monkeypatch.setenv("ROTA_TARGET", "other")
    assert_error(rota("wait", TASK, "--merged"), USAGE, "refused")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("target")
def test_wait_needs_the_hub_for_the_target(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    monkeypatch.delenv("ROTA_HUB")
    assert_error(rota("wait", TASK, "--merged"), USAGE, "usage")
    assert not env.token_calls.exists()


# rota wait --pr: a pull request without a task


@pytest.fixture
def pr_session(monkeypatch: pytest.MonkeyPatch, target: None) -> None:
    monkeypatch.setenv("ROTA_TARGET", TARGET)


@pytest.fixture
def fast_pr_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the real pull request waiter through the CLI without real sleeping."""
    moment = WaitTime()
    monkeypatch.setattr(
        waiter,
        "wait_for_pull_request",
        functools.partial(
            waiter.wait_for_pull_request, sleep=moment.sleep, clock=moment.clock
        ),
    )


def pr_wait_output(**values: object) -> dict[str, object]:
    return wait_output(**{"task_id": None, "state": None, **values})


@pytest.mark.usefixtures("pr_session")
@pytest.mark.parametrize("value", ["7", URL, "https://github.com/Owner/SAMPLE/pull/7"])
def test_wait_pr_exits_0_on_a_merge(
    rota: Call, env: Env, reviews: FakeReview, value: str
) -> None:
    add_token_script(env)
    reviews.states = [pr_review("MERGED", labels=("verify-deep",))]
    code, data = rota("wait", "--pr", value, "--merged")
    assert code == 0, data
    assert data == pr_wait_output(review_label="verify-deep")
    assert token_call_count(env) == 1


@pytest.mark.usefixtures("pr_session")
def test_wait_pr_accepts_the_options_in_any_order(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    add_token_script(env)
    reviews.states = [pr_review("MERGED")]
    code, data = rota("wait", "--merged", "--pr", "7")
    assert code == 0, data
    assert data == pr_wait_output()


@pytest.mark.usefixtures("pr_session", "fast_pr_wait")
def test_wait_pr_adds_the_deep_label(rota: Call, env: Env, reviews: FakeReview) -> None:
    add_token_script(env)
    reviews.comparison = Comparison(behind_by=0, files=("docs/a.md",), truncated=False)
    reviews.states = [pr_review(), pr_review("MERGED", labels=("verify-deep",))]
    code, data = rota("wait", "--pr", "7", "--merged")
    assert code == 0, data
    assert data == pr_wait_output(review_label="verify-deep", checks=2)
    assert reviews.labels == [("add", "verify-deep")]


@pytest.mark.usefixtures("pr_session")
def test_wait_pr_exits_50_on_a_close_without_a_merge(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    add_token_script(env)
    reviews.states = [pr_review("CLOSED")]
    code, data = rota("wait", "--pr", "7", "--merged")
    assert code == 50, data
    assert data == pr_wait_output(
        pr_state="CLOSED", merged=False, merged_at=None, outcome="closed"
    )


@pytest.mark.usefixtures("pr_session")
def test_wait_pr_exits_61_on_a_failed_required_check(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    add_token_script(env)
    reviews.states = [pr_review(checks={"ci": CheckResult.FAILED})]
    code, data = rota("wait", "--pr", "7", "--merged")
    assert code == 61, data
    assert data == pr_wait_output(
        pr_state="OPEN",
        merged=False,
        merged_at=None,
        outcome="checks_failed",
        failed_checks=["ci"],
    )
    assert reviews.labels == []


@pytest.mark.usefixtures("pr_session")
def test_wait_pr_exits_63_when_the_head_is_behind(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    add_token_script(env)
    reviews.states = [pr_review()]
    reviews.comparison = Comparison(behind_by=1, files=("src/app.py",), truncated=False)
    code, data = rota("wait", "--pr", "7", "--merged")
    assert code == 63, data
    assert data["outcome"] == "behind"
    assert reviews.labels == []


@pytest.mark.usefixtures("pr_session", "fast_pr_wait")
def test_wait_pr_notifies_with_the_pull_request_number(
    rota: Call, env: Env, reviews: FakeReview, sent: list[dict[str, object]]
) -> None:
    add_token_script(env)
    waiting = pr_review(labels=("needs-user",))
    reviews.states = [waiting, waiting, pr_review("MERGED")]
    code, data = rota("wait", "--pr", URL, "--merged")
    assert code == 0, data
    assert data["notified"] == ["user_wait"]
    assert len(sent) == 1
    assert_notified(sent[0], env, "user_wait", task_id="pr-7")


@pytest.mark.usefixtures("pr_session")
def test_wait_pr_refuses_a_branch_without_required_checks(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    add_token_script(env)
    reviews.states = [pr_review()]
    reviews.rules = RequiredChecks(names=(), strict=True)
    assert_error(rota("wait", "--pr", "7", "--merged"), USAGE, "refused")
    assert reviews.labels == []


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("merged", 0),
        ("closed", 50),
        ("limit", 60),
        ("checks_failed", 61),
        ("changes_requested", 62),
        ("behind", 63),
    ],
)
@pytest.mark.usefixtures("pr_session")
def test_wait_pr_exits_by_the_outcome(
    rota: Call, monkeypatch: pytest.MonkeyPatch, outcome: str, code: int
) -> None:
    def fake(conn: sqlite3.Connection, pr: str, **kwargs: object) -> object:
        return waiter.MergeWaitReport(
            task_id=None,
            state=None,
            pr_url=URL,
            pr_state="OPEN",
            merged=False,
            merged_at=None,
            checks=1,
            outcome=waiter.Outcome(outcome),
            review_label="verify-deep",
            failed_checks=("ci",),
            notified=("user_wait",),
        )

    monkeypatch.setattr(waiter, "wait_for_pull_request", fake)
    result = rota("wait", "--pr", "7", "--merged")
    assert result[0] == code, result
    assert result[1] == pr_wait_output(
        pr_state="OPEN",
        merged=False,
        merged_at=None,
        outcome=outcome,
        review_label="verify-deep",
        failed_checks=["ci"],
        notified=["user_wait"],
    )


@pytest.mark.parametrize(
    ("value", "options", "interval", "limit", "number"),
    [
        ("7", (), 60, 720, "7"),
        (URL, ("--interval", "5"), 5, 720, "7"),
        ("https://github.com/Owner/Sample/pull/123", ("--max-wait", "7"), 60, 7, "123"),
    ],
)
@pytest.mark.usefixtures("pr_session")
def test_wait_pr_passes_its_options_and_the_target_to_the_waiter(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    sent: list[dict[str, object]],
    value: str,
    options: tuple[str, ...],
    interval: int,
    limit: int,
    number: str,
) -> None:
    seen: dict[str, object] = {}

    def fake(conn: sqlite3.Connection, pr: str, **kwargs: object) -> object:
        seen.update(kwargs, pr=pr)
        return waiter.MergeWaitReport(
            task_id=None,
            state=None,
            pr_url=URL,
            pr_state="MERGED",
            merged=True,
            merged_at=None,
            checks=1,
            outcome=waiter.Outcome.MERGED,
            review_label=None,
            failed_checks=(),
            notified=(),
        )

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("rota wait --pr must not call wait_for_merge")

    monkeypatch.setattr(waiter, "wait_for_pull_request", fake)
    monkeypatch.setattr(waiter, "wait_for_merge", unexpected)
    code, data = rota("wait", "--pr", value, "--merged", *options)
    assert code == 0, data
    assert seen["pr"] == value
    assert seen["interval_sec"] == interval
    assert seen["max_wait_min"] == limit
    target = seen["target"]
    assert isinstance(target, config.Target)
    assert (target.name, target.github, target.default_branch) == (
        TARGET,
        "owner/sample",
        "main",
    )
    assert callable(seen["token"])
    assert token_call_count(env) == 0
    notify_event = seen["notify"]
    assert callable(notify_event)
    notify_event("review_stalled")
    assert len(sent) == 1
    assert_notified(sent[0], env, "review_stalled", task_id=f"pr-{number}")


@pytest.mark.usefixtures("pr_session")
@pytest.mark.parametrize(
    "args",
    [
        ("wait", "--pr", "7"),
        ("wait", "--merged"),
        ("wait", TASK, "--pr", "7", "--merged"),
        ("wait",),
    ],
)
def test_wait_needs_merged_and_exactly_one_of_id_and_pr(
    rota: Call, env: Env, args: tuple[str, ...]
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    assert_error(rota(*args), USAGE, "usage")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("target")
def test_wait_pr_needs_a_session_target(rota: Call, env: Env) -> None:
    add_token_script(env)
    assert_error(rota("wait", "--pr", "7", "--merged"), USAGE, "refused")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize("name", ["", "other"])
def test_wait_pr_refuses_a_session_target_that_is_not_registered(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    add_token_script(env)
    monkeypatch.setenv("ROTA_TARGET", name)
    assert_error(rota("wait", "--pr", "7", "--merged"), USAGE, "refused")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("pr_session")
@pytest.mark.parametrize(
    "value",
    ["0", "07", "abc", "https://github.com/other/sample/pull/7", f"{URL}/files"],
)
def test_wait_pr_refuses_a_bad_pull_request(rota: Call, env: Env, value: str) -> None:
    add_token_script(env)
    assert_error(rota("wait", "--pr", value, "--merged"), USAGE, "refused")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("pr_session")
@pytest.mark.parametrize("state", [TaskState.PR_OPEN, TaskState.CLOSED])
def test_wait_pr_refuses_a_pull_request_of_a_task(
    rota: Call, env: Env, state: TaskState
) -> None:
    insert(env, state=state, pr_url=URL)
    add_token_script(env)
    assert_error(rota("wait", "--pr", "7", "--merged"), USAGE, "refused")
    assert not env.token_calls.exists()
    assert state_of(env) is state


@pytest.mark.usefixtures("pr_session")
def test_wait_pr_needs_the_hub(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_token_script(env)
    monkeypatch.delenv("ROTA_HUB")
    assert_error(rota("wait", "--pr", "7", "--merged"), USAGE, "usage")
    assert not env.token_calls.exists()


@pytest.mark.usefixtures("pr_session", "fast_pr_wait")
def test_wait_pr_leaves_other_tasks_alone(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    insert(env, state=TaskState.READY)
    add_token_script(env)
    reviews.states = [pr_review(), pr_review("MERGED")]
    code, data = rota("wait", "--pr", "7", "--merged")
    assert code == 0, data
    assert state_of(env) is TaskState.READY


@pytest.mark.usefixtures("target", "fast_wait")
def test_wait_exits_70_after_ten_failed_checks_without_the_token(
    rota: Call, env: Env, reviews: FakeReview
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env)
    reviews.error = GitHubError(f"api graphql: failed with {TOKEN}")
    result = rota("wait", TASK, "--merged")
    assert_error(result, INTERNAL, "internal")
    assert TOKEN not in str(result[1])
    assert token_call_count(env) == 10
    assert state_of(env) is TaskState.PR_OPEN


@pytest.mark.usefixtures("target", "fast_wait")
def test_wait_exits_70_after_ten_token_failures_without_the_script_output(
    rota: Call, env: Env
) -> None:
    insert(env, pr_url=URL)
    add_token_script(env, code=1)
    result = rota("wait", TASK, "--merged")
    assert_error(result, INTERNAL, "internal")
    assert TOKEN not in str(result[1])
    assert "stderr-secret" not in str(result[1])
    assert token_call_count(env) == 10


# TODO.md


def todo_of(env: Env, target: str = TARGET) -> str:
    return config.target_paths(env.rota_home, target).todo.read_text(encoding="utf-8")


def todo_state(env: Env, task_id: str = TASK) -> str | None:
    """Return a task's state in TODO.md, or None before TODO.md shows it."""
    if not env.paths.todo.exists():
        return None
    found = re.search(rf"\| {task_id} \| {TITLE} \| (\w+) \|", todo_of(env))
    return None if found is None else found.group(1)


# A flow makes every call before it asserts on new behavior, so that a stub
# cannot hide a later call from the transition check in transitions.py.


@pytest.mark.usefixtures("target")
def test_each_state_change_rewrites_todo(rota: Call, env: Env) -> None:
    worktree = prepare(rota, env)
    seen = [todo_state(env)]
    commit_tests(worktree)
    codes = [rota("dispatch", TASK)[0]]
    seen.append(todo_state(env))
    codes.append(rota("run", TASK)[0])
    seen.append(todo_state(env))
    codes.append(rota("gate", TASK)[0])
    seen.append(todo_state(env))
    assert codes == [0, 0, 0]
    assert seen == ["prepared", "reserved", "judging", "ready"]


@pytest.mark.usefixtures("target")
def test_discard_rewrites_todo(rota: Call, env: Env) -> None:
    judge(rota, env)
    code = rota("discard", TASK)[0]
    assert code == 0
    assert todo_state(env) == "discarded"


@pytest.mark.usefixtures("target")
def test_a_run_shows_running_while_the_agent_works(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    reserve(rota, env)
    states: list[str] = []
    real = render.write_todo

    def record(path: Path, text: str) -> None:
        states.append(re.search(rf"\| {TASK} \| {TITLE} \| (\w+) \|", text).group(1))
        real(path, text)

    monkeypatch.setattr(render, "write_todo", record)
    assert rota("run", TASK)[0] == 0
    assert states == ["running", "judging"]


@pytest.mark.usefixtures("target")
def test_a_blocked_run_writes_the_settled_state(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    reserve(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "blocked")
    assert rota("run", TASK)[0] == 30
    assert f"| {TASK} | {TITLE} | blocked |" in todo_of(env)


def test_next_rewrites_each_target_with_its_own_tasks(rota: Call, env: Env) -> None:
    add_blocked_chain(env, TARGET, "mine")
    add_blocked_chain(env, "other", "theirs")
    assert rota("next")[0] == 0
    mine, theirs = todo_of(env), todo_of(env, "other")
    assert "mine-waiting" in mine and "theirs-waiting" not in mine
    assert "theirs-waiting" in theirs and "mine-waiting" not in theirs
    assert "- mine-waiting blocked: mine-cause" in mine


def test_a_refused_command_still_rewrites_and_keeps_its_answer(
    rota: Call, env: Env
) -> None:
    insert(env)
    assert_error(rota("dispatch", "missing"), USAGE, "refused")
    assert f"| {TASK} | {TITLE} | pr_open |" in todo_of(env)


def test_reading_commands_do_not_write_todo(rota: Call, env: Env) -> None:
    insert(env)
    assert rota("status")[0] == 0
    assert_error(rota("wait", TASK), USAGE, "usage")
    assert not env.paths.todo.exists()


@pytest.mark.usefixtures("target")
def test_todo_stays_out_of_every_work_tree(rota: Call, env: Env, repo: Path) -> None:
    worktree = judge(rota, env)
    assert env.paths.todo.is_file()
    for place in (repo, worktree, env.hub):
        assert not list(place.rglob("TODO.md")), place
    assert git(repo, "status", "--porcelain") == ""
    assert git(worktree, "status", "--porcelain", "--", "TODO.md") == ""


@pytest.mark.usefixtures("target")
def test_a_failed_rewrite_only_warns(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reserve(rota, env)

    def fail(path: Path, text: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(render, "write_todo", fail)
    assert main(["run", TASK]) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert captured.out.count("\n") == 1
    assert (data["ok"], data["status"], data["state"]) == (True, "DONE", "judging")
    assert state_of(env) is TaskState.JUDGING
    assert "TODO.md 갱신 실패: disk full" in captured.err


def test_one_failed_target_does_not_stop_the_others(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    insert(env, "mine", target=TARGET)
    insert(env, "theirs", target="other")
    bad = config.target_paths(env.rota_home, TARGET).todo
    real = render.write_todo

    def fail_one(path: Path, text: str) -> None:
        if path == bad:
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(render, "write_todo", fail_one)
    assert main(["next"]) == 0
    assert "disk full" in capsys.readouterr().err
    assert "theirs" in todo_of(env, "other")


@pytest.mark.usefixtures("target")
def test_a_failed_rewrite_does_not_show_the_token(
    env: Env,
    rota: Call,
    pr_calls: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_ready(rota, env)
    add_token_script(env)

    def fail(path: Path, text: str) -> None:
        raise OSError(f"bad {TOKEN}")

    monkeypatch.setattr(render, "write_todo", fail)
    assert main(["pr", TASK]) == 0
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert "[REDACTED]" in captured.err


# rota pr head


@pytest.mark.usefixtures("target")
def test_pr_reports_the_pushed_commit(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    sha = "318f3dd" + "0" * 33

    def fake(conn: sqlite3.Connection, spec: object, target: object, **kwargs: object):
        store.update_task(conn, TASK, pushed_sha=sha, at="2026-01-02T00:00:00+00:00")
        return PullRequestReport(state=TaskState.PR_OPEN, pr_url=URL)

    monkeypatch.setattr(prflow, "open_pull_request", fake)
    assert rota("pr", TASK)[1]["head_sha"] == sha


# rota watch


def test_watch_once_prints_the_table_and_touches_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    insert(env)
    add_token_script(env)
    monkeypatch.delenv("ROTA_HUB")
    assert main(["watch", "--once"]) == 0
    captured = capsys.readouterr()
    assert f"| {TASK} | {TITLE} | pr_open |" in captured.out
    with pytest.raises(json.JSONDecodeError):
        json.loads(captured.out)
    assert captured.err == ""
    assert not env.token_calls.exists()
    assert not env.paths.todo.exists()
    assert state_of(env) is TaskState.PR_OPEN


def test_watch_shows_only_the_session_target(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    add_blocked_chain(env, TARGET, "mine")
    add_blocked_chain(env, "other", "theirs")
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    assert main(["watch", "--once"]) == 0
    out = capsys.readouterr().out
    assert "mine-waiting" in out
    assert "theirs-waiting" not in out


@pytest.mark.parametrize(
    ("args", "interval", "once"),
    [((), 2, False), (("--interval", "7"), 7, False), (("--once",), 2, True)],
)
def test_watch_passes_its_options(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
    interval: int,
    once: bool,
) -> None:
    seen: dict[str, object] = {}

    def fake(frame: object, *, interval_sec: int, once: bool) -> int:
        seen.update(interval_sec=interval_sec, once=once)
        return 0

    monkeypatch.setattr(watch, "watch", fake)
    assert main(["watch", *args]) == 0
    assert seen == {"interval_sec": interval, "once": once}
    assert capsys.readouterr().out == ""


def test_watch_returns_the_loop_code_without_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(watch, "watch", lambda frame, **kwargs: 70)
    assert main(["watch", "--once"]) == 70
    assert capsys.readouterr().out == ""


def test_each_frame_reads_the_current_state(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    texts: list[str] = []

    def fake(frame, **kwargs: object) -> int:
        texts.append(frame())
        insert(env)
        texts.append(frame())
        return 0

    monkeypatch.setattr(watch, "watch", fake)
    assert main(["watch"]) == 0
    assert TASK not in texts[0]
    assert TASK in texts[1]


@pytest.mark.parametrize("value", ["0", "-1", "x"])
def test_watch_refuses_a_bad_interval(rota: Call, value: str) -> None:
    assert_error(rota("watch", "--interval", value), USAGE, "usage")


# notifications

TOPIC = "zq7Kx9mP2vLw4RtY8nBcHs3D"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> object:
    """Fail the test if anything reaches the real urlopen."""
    calls: list[object] = []

    def guard(*args: object, **kwargs: object) -> None:
        calls.append(args)
        raise AssertionError("network used")

    monkeypatch.setattr(urllib.request, "urlopen", guard)
    yield calls
    assert calls == []


def write_notify_config(env: Env, mode: int = 0o600, method: str = "ntfy") -> None:
    text = f'[notify]\nmethod = "{method}"\n'
    if method == "ntfy":
        text += f'topic = "{TOPIC}"\n'
    path = config.config_path(env.rota_home)
    write(path, text)
    path.chmod(mode)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def fake(event: str, **kwargs: object) -> notify.Outcome:
        calls.append({"event": event, **kwargs})
        return notify.Outcome.SENT

    monkeypatch.setattr(notify, "send", fake)
    return calls


def assert_notified(
    call: dict[str, object], env: Env, event: str, *, task_id: str = TASK
) -> None:
    assert call["event"] == event
    assert call["target"] == TARGET
    assert call["task_id"] == task_id
    assert call["rota_home"] == env.rota_home
    assert call["home"] == env.home
    assert isinstance(call["settings"], config.Config)
    now = call["now"]
    assert now.tzinfo is not None
    assert call.get("dedup", True) is True
    assert "transport" not in call


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("scenario", "code", "event"),
    [
        ("blocked", 30, "blocked"),
        ("usage_limit", 40, "quota"),
        ("success", 0, None),
        ("partial", 10, None),
        ("report_missing", 20, None),
        ("out_of_scope", 20, None),
    ],
)
def test_run_notifies_only_when_it_moves_to_blocked(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    sent: list[dict[str, object]],
    scenario: str,
    code: int,
    event: str | None,
) -> None:
    reserve(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", scenario)
    result = rota("run", TASK)
    assert result[0] == code, result
    if event is None:
        assert sent == []
    else:
        assert len(sent) == 1
        assert_notified(sent[0], env, event)
        assert state_of(env) is TaskState.BLOCKED


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize("scenario", ["blocked", "usage_limit"])
def test_a_failing_notification_does_not_change_the_run(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    write_notify_config(env)
    calls: list[str] = []

    def failed(event: str, **kwargs: object) -> None:
        calls.append(event)
        raise RuntimeError(f"cannot reach https://ntfy.sh/{TOPIC}")

    monkeypatch.setattr(notify, "send", failed)
    reserve(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", scenario)
    code, data = rota("run", TASK)
    err = capsys.readouterr().err
    assert len(calls) == 1
    assert code == (30 if scenario == "blocked" else 40)
    assert data["ok"] is True
    assert data["state"] == "blocked"
    assert state_of(env) is TaskState.BLOCKED
    assert TOPIC not in json.dumps(data)
    assert TOPIC not in err
    assert re.search("[가-힣]", err)


@pytest.mark.usefixtures("target")
def test_a_blocked_run_with_notifications_disabled_sends_nothing(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    reserve(rota, env)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "blocked")
    code, data = rota("run", TASK)
    assert code == 30, data
    assert data["state"] == "blocked"


@pytest.mark.usefixtures("target")
def test_pr_notifies_a_user_check_and_reports_it(
    rota: Call,
    env: Env,
    pr_calls: list[dict[str, object]],
    sent: list[dict[str, object]],
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    pr_calls[0]["report"][0] = PullRequestReport(
        state=TaskState.PR_OPEN, pr_url=URL, user_check=True
    )
    code, data = rota("pr", TASK)
    assert code == 0, data
    assert data["user_check"] is True
    assert len(sent) == 1
    assert_notified(sent[0], env, "needs_review")


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    "report",
    [
        PullRequestReport(state=TaskState.PR_OPEN, pr_url=URL),
        PullRequestReport(state=TaskState.CONFLICT, conflicts=("src/app.py",)),
        PullRequestReport(state=TaskState.JUDGING, detail="G2 failed"),
        PullRequestReport(state=TaskState.CONFLICT, user_check=True),
    ],
)
def test_pr_does_not_notify_without_an_open_user_check(
    rota: Call,
    env: Env,
    pr_calls: list[dict[str, object]],
    sent: list[dict[str, object]],
    report: PullRequestReport,
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    pr_calls[0]["report"][0] = report
    code, data = rota("pr", TASK)
    assert code == (0 if report.state is TaskState.PR_OPEN else 20), data
    assert data["user_check"] is report.user_check
    assert sent == []


@pytest.mark.usefixtures("target")
def test_a_failing_needs_review_notification_does_not_change_the_pr(
    rota: Call,
    env: Env,
    pr_calls: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_notify_config(env)
    make_ready(rota, env)
    add_token_script(env)
    pr_calls[0]["report"][0] = PullRequestReport(
        state=TaskState.PR_OPEN, pr_url=URL, user_check=True
    )

    calls: list[str] = []

    def failed(event: str, **kwargs: object) -> None:
        calls.append(event)
        raise RuntimeError(f"{TOPIC} {TOKEN}")

    monkeypatch.setattr(notify, "send", failed)
    code, data = rota("pr", TASK)
    err = capsys.readouterr().err
    assert calls == ["needs_review"]
    assert code == 0, data
    assert data["state"] == "pr_open"
    assert data["pr_url"] == URL
    assert data["user_check"] is True
    assert state_of(env) is TaskState.READY
    assert TOPIC not in err and TOKEN not in err
    assert TOPIC not in json.dumps(data)


@pytest.mark.usefixtures("target")
def test_the_topic_is_removed_from_command_output(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_notify_config(env)

    def failed(*args: object, **kwargs: object) -> None:
        raise RuntimeError(f"leaked {TOPIC} here")

    monkeypatch.setattr(scheduler, "next_reservations", failed)
    result = rota("next")
    assert_error(result, INTERNAL, "internal")
    assert TOPIC not in json.dumps(result[1])
    assert "leaked [REDACTED] here" in str(result[1]["message"])


@pytest.mark.usefixtures("target")
def test_pr_issues_the_token_through_credentials(
    rota: Call,
    env: Env,
    pr_calls: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_ready(rota, env)
    issued: list[Path] = []

    def fake_issue(rota_home: Path, secrets: list[str]) -> str:
        issued.append(rota_home)
        secrets.append("fake-issued-token")
        return "fake-issued-token"

    monkeypatch.setattr(credentials, "issue_token", fake_issue)
    code, data = rota("pr", TASK)
    assert code == 0, data
    assert issued == [env.rota_home]
    assert pr_calls[1]["token"] == "fake-issued-token"


# rota notify test


class FakeUrlopen:
    def __init__(self, error: Exception | None = None) -> None:
        self.requests: list[tuple[urllib.request.Request, float]] = []
        self.error = error

    def __call__(self, request: urllib.request.Request, timeout: float) -> object:
        self.requests.append((request, timeout))
        if self.error is not None:
            raise self.error
        return io.BytesIO(b"{}")


def notify_test(
    rota: Call, monkeypatch: pytest.MonkeyPatch, fake: FakeUrlopen
) -> tuple[int, dict[str, object]]:
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return rota("notify", "test")


def test_notify_test_sends_without_deduplication_or_a_hub(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_notify_config(env)
    monkeypatch.delenv("ROTA_HUB")
    fake = FakeUrlopen()
    first = notify_test(rota, monkeypatch, fake)
    second = notify_test(rota, monkeypatch, fake)
    assert first == (0, {"ok": True, "result": "sent"})
    assert second == (0, {"ok": True, "result": "sent"})
    assert len(fake.requests) == 2
    request, timeout = fake.requests[0]
    assert request.full_url == "https://ntfy.sh/" + TOPIC
    assert request.get_method() == "POST"
    assert request.data == b"rota test"
    assert timeout == 5
    assert not config.notify_state_path(env.rota_home).exists()
    assert not config.state_db_path(env.rota_home).exists()


def test_notify_test_ignores_rota_target(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_notify_config(env)
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    fake = FakeUrlopen()
    assert notify_test(rota, monkeypatch, fake) == (0, {"ok": True, "result": "sent"})
    assert fake.requests[0][0].data == b"rota test"


@pytest.mark.parametrize(
    ("setup", "result"),
    [
        ("missing", "disabled"),
        ("none", "disabled"),
        ("open", "refused_permissions"),
        ("failing", "failed"),
    ],
)
def test_notify_test_reports_why_nothing_was_sent(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    setup: str,
    result: str,
) -> None:
    if setup == "none":
        write_notify_config(env, method="none")
    elif setup == "open":
        write_notify_config(env, 0o644)
    elif setup == "failing":
        write_notify_config(env)
    error = OSError(f"POST https://ntfy.sh/{TOPIC} failed")
    fake = FakeUrlopen(error if setup == "failing" else None)
    code, data = notify_test(rota, monkeypatch, fake)
    err = capsys.readouterr().err
    assert code == 20, data
    assert set(data) == {"ok", "error", "result", "message"}
    assert data["ok"] is False
    assert data["error"] == result
    assert data["result"] == result
    assert re.search("[가-힣]", str(data["message"]))
    assert TOPIC not in json.dumps(data)
    assert TOPIC not in err
    assert len(fake.requests) == (1 if setup == "failing" else 0)
    assert not config.notify_state_path(env.rota_home).exists()


def test_notify_test_with_a_bad_config_is_refused(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(config.config_path(env.rota_home), '[notify]\nmethod = "ntfy"\n')
    result = notify_test(rota, monkeypatch, FakeUrlopen())
    assert_error(result, USAGE, "refused")


@pytest.mark.parametrize("args", [("notify",), ("notify", "nosuch")])
def test_notify_needs_the_test_subcommand(rota: Call, args: tuple[str, ...]) -> None:
    assert_error(rota(*args), USAGE, "usage")


# rota open and rota watch --panels (M13)

from rota import cli as cli_module  # noqa: E402
from rota import selfcheck, selfcheck_codex  # noqa: E402
from rota.selfcheck import ClaudeReport, CurrentCheck, SwitchReport  # noqa: E402
from rota.selfcheck_codex import CodexReport  # noqa: E402
from rota.terminal import (  # noqa: E402
    MainPaneStatus,
    PaneRecord,
    TerminalError,
    record_path,
    save_record,
)

CLAUDE_BIN = "/opt/claude/bin/claude"
CODEX_BIN = "/opt/codex/bin/codex"
AGENTS_CONFIG = f'[agents]\nclaude = "{CLAUDE_BIN}"\ncodex = "{CODEX_BIN}"\n'


class FakeTerminal:
    def __init__(self, session: str, record: Path, *, exists: bool = False) -> None:
        self.session = session
        self.record = record
        self.exists = exists
        self.calls: list[tuple[object, ...]] = []
        self.next_id = 1
        self.fail_open = False
        self.pane_status = MainPaneStatus.ALIVE

    def _pane(self) -> str:
        pane = f"%{self.next_id}"
        self.next_id += 1
        return pane

    def has_session(self) -> bool:
        self.calls.append(("has_session",))
        return self.exists

    def open_session(self, *, cwd: Path, env: dict[str, str], command: object) -> str:
        self.calls.append(("open", cwd, dict(env), list(command)))  # type: ignore[call-overload]
        if self.fail_open:
            raise TerminalError("duplicate session")
        return self._pane()

    def terminal_split(
        self,
        command: object,
        *,
        target: str | None = None,
        vertical: bool = False,
        percent: int | None = None,
    ) -> str:
        self.calls.append(("split", list(command), target, vertical, percent))  # type: ignore[call-overload]
        return self._pane()

    def main_pane_status(self, claude: object) -> MainPaneStatus:
        self.calls.append(("main_pane_status", claude))
        return self.pane_status

    def respawn_main(self, *, cwd: Path, env: dict[str, str], command: object) -> str:
        self.calls.append(("respawn", cwd, dict(env), list(command)))  # type: ignore[call-overload]
        return "%1"

    def close_pane(self, pane: str) -> None:
        self.calls.append(("close", pane))

    def live_panes(self) -> frozenset[str]:
        self.calls.append(("live",))
        return frozenset()

    def attach_argv(self, environ: object) -> list[str]:
        return ["tmux", "attach-session", "-t", f"={self.session}"]


class Terminals(list[FakeTerminal]):
    """Terminals made by the patched factory, with options for the next one."""

    def __init__(self) -> None:
        super().__init__()
        self.options: dict[str, bool] = {"exists": False, "fail_open": False}
        self.pane_status = MainPaneStatus.ALIVE


@pytest.fixture
def terminals(monkeypatch: pytest.MonkeyPatch) -> Terminals:
    made = Terminals()

    def factory(session: str, record: Path) -> FakeTerminal:
        terminal = FakeTerminal(session, record, exists=made.options["exists"])
        terminal.fail_open = made.options["fail_open"]
        terminal.pane_status = made.pane_status
        made.append(terminal)
        return terminal

    monkeypatch.setattr(cli_module, "_terminal", factory)
    monkeypatch.setattr(cli_module, "_interactive", lambda: False)
    return made


OPEN_AGENT = "---\nname: probe\ndescription: Probe.\ntools: Read\n---\nBody.\n"
OPEN_AGENTS_JSON = json.dumps(
    {"probe": {"description": "Probe.", "prompt": "Body.", "tools": ["Read"]}},
    ensure_ascii=False,
    sort_keys=True,
)


@pytest.fixture
def openable(env: Env, monkeypatch: pytest.MonkeyPatch, target: None) -> None:
    write(env.hub / "config" / "settings.json", "{}\n")
    write(env.hub / "config" / "main.md", "# Main rules\n")
    write(env.hub / "config" / "agents" / "probe.md", OPEN_AGENT)
    write(env.rota_home / "config", AGENTS_CONFIG)
    fake_current(monkeypatch)
    fake_codex_current(monkeypatch)
    fake_start(monkeypatch)
    hub_checks = Recorder(launcher_module.HubCheck(head_matches=True, latest=None))
    monkeypatch.setattr(launcher_module, "hub_check", hub_checks)


class Recorder(list[dict[str, object]]):
    """Calls of a faked function, with the value it returns or raises."""

    def __init__(self, value: object = None) -> None:
        super().__init__()
        self.value = value

    def __call__(self, *args: object, **kwargs: object) -> object:
        self.append({"args": args, **kwargs})
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value


CURRENT_OK = CurrentCheck("ok", None, "2.1.319")
CODEX_OK = CurrentCheck("ok", None, "0.160.0")
CURRENTS_OK = {"claude": CURRENT_OK.to_json(), "codex": CODEX_OK.to_json()}


def fake_current(
    monkeypatch: pytest.MonkeyPatch, value: object = CURRENT_OK
) -> Recorder:
    recorder = Recorder(value)
    monkeypatch.setattr(selfcheck, "check_current_claude", recorder)
    return recorder


def fake_codex_current(
    monkeypatch: pytest.MonkeyPatch, value: object = CODEX_OK
) -> Recorder:
    recorder = Recorder(value)
    monkeypatch.setattr(selfcheck_codex, "check_current_codex", recorder)
    return recorder


def fake_start(monkeypatch: pytest.MonkeyPatch, value: object = None) -> Recorder:
    recorder = Recorder(value)
    monkeypatch.setattr(cli_module, "_start_selfcheck", recorder)
    return recorder


def fake_send(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder(notify.Outcome.SENT)
    monkeypatch.setattr(notify, "send", recorder)
    return recorder


def pause_rows(env: Env) -> list[tuple[str, str | None]]:
    with closing(connect(env)) as conn:
        return [(p.reason, p.note) for p in store.list_pauses(conn)]


def write_agents(env: Env, candidate: dict[str, object] | None) -> None:
    write(
        env.rota_home / "agents.json",
        json.dumps(
            {
                "format": 1,
                "agents": {
                    "claude": {
                        "current": None,
                        "previous": None,
                        "candidate": candidate,
                    }
                },
            }
        ),
    )


def candidate_entry(
    version: str = "2.1.326", status: str = "ready"
) -> dict[str, object]:
    return {
        "version": version,
        "status": status,
        "sha256": "a" * 64 if status == "ready" else None,
        "path": f"/abs/versions/{version}" if status == "ready" else None,
        "pins_sha256": "b" * 64,
        "checks": [],
        "warnings": [],
        "at": "2026-11-20T00:00:00+00:00",
    }


NO_RECORD_WARNING = (
    "Claude Code 지금 버전 기록이 없어 새 배분을 멈췄습니다. "
    "selfcheck가 초기 기록을 만들면 풀립니다."
)
START_WARNING = "selfcheck를 시작하지 못했습니다."


def open_options(terminals: list[FakeTerminal]) -> dict[str, bool]:
    assert isinstance(terminals, Terminals)
    return terminals.options


@pytest.mark.usefixtures("openable")
def test_open_starts_the_main_session_and_panels(
    rota: Call, env: Env, repo: Path, terminals: list[FakeTerminal]
) -> None:
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data == {
        "ok": True,
        "target": TARGET,
        "session": f"rota-{TARGET}",
        "opened": True,
        "warnings": [],
        "attach": False,
        "respawned": False,
    }
    [terminal] = terminals
    assert terminal.session == f"rota-{TARGET}"
    assert terminal.record == record_path(env.paths.root)
    assert terminal.calls == [
        ("has_session",),
        (
            "open",
            repo,
            {
                "ROTA_TARGET": TARGET,
                "ROTA_HUB": str(env.hub),
                "ROTA_HOME": str(env.rota_home),
            },
            [
                CLAUDE_BIN,
                "--model",
                "opus",
                "--settings",
                str(env.paths.root / "claude-settings.json"),
                "--append-system-prompt-file",
                str(env.hub / "config" / "main.md"),
                "--agents",
                OPEN_AGENTS_JSON,
                "--remote-control",
            ],
        ),
        ("split", ["rota", "watch", "--panels"], "%1", False, 40),
        (
            "split",
            ["tail", "-F", str(env.paths.logs / "subagents.log")],
            "%2",
            True,
            30,
        ),
    ]
    assert env.paths.logs.is_dir()
    assert pause_rows(env) == []
    assert cli_module._start_selfcheck == [  # type: ignore[comparison-overlap]
        {"args": (env.rota_home, env.hub)}
    ]


@pytest.mark.usefixtures("openable")
def test_open_reattaches_to_an_existing_session(
    rota: Call, terminals: list[FakeTerminal]
) -> None:
    open_options(terminals)["exists"] = True
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["opened"] is False
    assert data["warnings"] == []
    assert terminals[0].calls == [
        ("has_session",),
        ("main_pane_status", Path(CLAUDE_BIN)),
    ]
    assert cli_module._start_selfcheck == []  # type: ignore[comparison-overlap]


@pytest.mark.usefixtures("openable")
def test_open_reports_selfcheck_and_dirty_warnings(
    rota: Call,
    repo: Path,
    terminals: list[FakeTerminal],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_current(monkeypatch, CurrentCheck("mismatch", "sha256", "2.1.319"))
    write(repo / "scratch.txt")
    code, data = rota("open", TARGET)
    assert code == 0, data
    warnings = data["warnings"]
    assert isinstance(warnings, list) and len(warnings) == 2
    assert warnings[0] == (
        "Claude Code가 마지막 전환 기록과 다릅니다(sha256). 새 배분을 멈췄습니다."
    )


@pytest.mark.usefixtures("openable")
def test_open_checks_the_configured_claude_path(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    current = fake_current(monkeypatch)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert current == [
        {"args": (), "rota_home": env.rota_home, "claude_path": Path(CLAUDE_BIN)}
    ]
    assert data["warnings"] == []


@pytest.mark.usefixtures("openable")
def test_open_pauses_dispatch_and_notifies_once_without_a_record(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_current(monkeypatch, CurrentCheck("no_record", None, None))
    sent = fake_send(monkeypatch)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["warnings"] == [NO_RECORD_WARNING]
    assert pause_rows(env) == [("agent_unverified", "claude=no_record")]
    assert [(c["args"], c["target"]) for c in sent] == [
        (("agent_unverified",), "claude")
    ]
    open_options(terminals)["exists"] = True
    rota("open", TARGET)
    assert len(sent) == 1
    assert pause_rows(env) == [("agent_unverified", "claude=no_record")]


@pytest.mark.usefixtures("openable")
def test_open_records_the_mismatch_reason_in_the_pause(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_current(monkeypatch, CurrentCheck("error", "state", None))
    fake_send(monkeypatch)
    rota("open", TARGET)
    assert pause_rows(env) == [("agent_unverified", "claude=error:state")]


@pytest.mark.usefixtures("openable")
def test_open_lifts_the_pause_when_the_version_is_verified(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_current(monkeypatch, CurrentCheck("mismatch", "path", "2.1.319"))
    fake_send(monkeypatch)
    rota("open", TARGET)
    assert pause_rows(env) == [("agent_unverified", "claude=mismatch:path")]
    fake_current(monkeypatch)
    open_options(terminals)["exists"] = True
    rota("open", TARGET)
    assert pause_rows(env) == []


@pytest.mark.usefixtures("openable")
def test_open_announces_a_ready_candidate(
    rota: Call, env: Env, terminals: list[FakeTerminal]
) -> None:
    write_agents(env, candidate_entry())
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["warnings"] == [
        "Claude Code 2.1.326 후보가 검증을 통과했습니다. "
        "전환하려면 사용자가 rota selfcheck --apply를 실행하세요."
    ]


@pytest.mark.usefixtures("openable")
@pytest.mark.parametrize("status", ["failed", "not_automated"])
def test_open_does_not_announce_other_candidates(
    rota: Call, env: Env, terminals: list[FakeTerminal], status: str
) -> None:
    write_agents(env, candidate_entry(status=status))
    assert rota("open", TARGET)[1]["warnings"] == []


@pytest.mark.usefixtures("openable")
def test_open_ignores_an_unreadable_agents_file(
    rota: Call, env: Env, terminals: list[FakeTerminal]
) -> None:
    write(env.rota_home / "agents.json", "{not json")
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["warnings"] == []


@pytest.mark.usefixtures("openable")
@pytest.mark.parametrize(
    "error", [OSError("spawn"), config.ConfigError("Cannot locate rota")]
)
def test_open_continues_when_selfcheck_cannot_start(
    rota: Call,
    repo: Path,
    terminals: list[FakeTerminal],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    fake_start(monkeypatch, error)
    write(repo / "scratch.txt")
    code, data = rota("open", TARGET)
    assert code == 0, data
    warnings = data["warnings"]
    assert isinstance(warnings, list) and len(warnings) == 2
    assert warnings[-1] == START_WARNING
    assert len(terminals[0].calls) == 4


@pytest.mark.usefixtures("openable")
def test_open_attaches_after_printing_json(
    terminals: list[FakeTerminal],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[str, list[str], str]] = []

    def execvp(file: str, argv: list[str]) -> None:
        calls.append((file, list(argv), capsys.readouterr().out))

    monkeypatch.setattr(cli_module, "_interactive", lambda: True)
    monkeypatch.setattr(os, "execvp", execvp)
    assert main(["open", TARGET]) == 0
    [(file, argv, printed)] = calls
    assert file == "tmux"
    assert argv == ["tmux", "attach-session", "-t", f"=rota-{TARGET}"]
    data = json.loads(printed)
    assert data["ok"] is True and data["attach"] is True


@pytest.mark.usefixtures("openable")
def test_open_flushes_the_json_before_it_attaches(
    terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = io.BytesIO()
    # A block-buffered stream, as when stdout is not a terminal.
    stream = io.TextIOWrapper(io.BufferedWriter(raw, 1 << 20), encoding="utf-8")
    flushed: list[bytes] = []
    monkeypatch.setattr(cli_module, "_interactive", lambda: True)
    monkeypatch.setattr(os, "execvp", lambda file, argv: flushed.append(raw.getvalue()))
    monkeypatch.setattr(sys, "stdout", stream)
    assert main(["open", TARGET]) == 0
    [written] = flushed
    assert json.loads(written)["attach"] is True


@pytest.mark.usefixtures("openable")
def test_open_attach_failure_exits_70(
    terminals: list[FakeTerminal],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def execvp(file: str, argv: list[str]) -> None:
        raise OSError("no tmux")

    monkeypatch.setattr(cli_module, "_interactive", lambda: True)
    monkeypatch.setattr(os, "execvp", execvp)
    assert main(["open", TARGET]) == INTERNAL
    captured = capsys.readouterr()
    assert json.loads(captured.out)["attach"] is True
    assert captured.err.strip()


@pytest.mark.usefixtures("openable")
def test_open_no_attach_skips_exec(
    rota: Call, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    def execvp(file: str, argv: list[str]) -> None:
        raise AssertionError("must not attach")

    monkeypatch.setattr(cli_module, "_interactive", lambda: True)
    monkeypatch.setattr(os, "execvp", execvp)
    code, data = rota("open", TARGET, "--no-attach")
    assert code == 0, data
    assert data["attach"] is False


@pytest.mark.usefixtures("openable")
def test_open_refuses_without_a_claude_path(
    rota: Call, env: Env, terminals: list[FakeTerminal]
) -> None:
    write(env.rota_home / "config", "")
    assert_error(rota("open", TARGET), USAGE, "refused")
    assert all(call[0] != "open" for t in terminals for call in t.calls)


@pytest.mark.usefixtures("openable")
def test_open_refuses_an_unregistered_target(
    rota: Call, terminals: list[FakeTerminal]
) -> None:
    assert_error(rota("open", "other"), USAGE, "refused")
    assert terminals == []


@pytest.mark.usefixtures("openable")
def test_open_refuses_without_hook_settings(
    rota: Call, env: Env, terminals: list[FakeTerminal]
) -> None:
    (env.hub / "config" / "settings.json").unlink()
    assert_error(rota("open", TARGET), USAGE, "refused")
    assert all(call[0] != "open" for t in terminals for call in t.calls)


@pytest.mark.usefixtures("openable")
def test_open_refuses_without_main_rules(
    rota: Call, env: Env, terminals: list[FakeTerminal]
) -> None:
    (env.hub / "config" / "main.md").unlink()
    assert_error(rota("open", TARGET), USAGE, "refused")
    assert all(call[0] != "open" for t in terminals for call in t.calls)


@pytest.mark.usefixtures("openable")
def test_open_refuses_a_malformed_agent_definition(
    rota: Call, env: Env, terminals: list[FakeTerminal]
) -> None:
    write(env.hub / "config" / "agents" / "probe.md", "name: probe\n")
    assert_error(rota("open", TARGET), USAGE, "refused")
    assert all(call[0] != "open" for t in terminals for call in t.calls)


@pytest.mark.usefixtures("openable")
def test_open_requires_the_hub(
    rota: Call, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROTA_HUB")
    assert_error(rota("open", TARGET), USAGE, "usage")
    assert terminals == []


@pytest.mark.usefixtures("openable")
def test_open_refuses_a_terminal_failure(
    rota: Call, terminals: list[FakeTerminal]
) -> None:
    open_options(terminals)["fail_open"] = True
    assert_error(rota("open", TARGET), USAGE, "refused")


def test_the_real_terminal_factory(tmp_path: Path) -> None:
    terminal = cli_module._terminal("rota-x", tmp_path / "terminal.json")
    assert isinstance(terminal, cli_module.TmuxTerminal)


def test_watch_panels_requires_tmux_and_a_target(
    rota: Call, monkeypatch: pytest.MonkeyPatch, terminals: list[FakeTerminal]
) -> None:
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    assert_error(rota("watch", "--panels", "--once", unchecked=True), USAGE, "usage")
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    monkeypatch.delenv("ROTA_TARGET")
    assert_error(rota("watch", "--panels", "--once", unchecked=True), USAGE, "usage")
    assert terminals == []


def run_panels_tick(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    terminals: list[FakeTerminal],
    pane: str | None,
) -> FakeTerminal:
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    if pane is None:
        monkeypatch.delenv("TMUX_PANE", raising=False)
    else:
        monkeypatch.setenv("TMUX_PANE", pane)
    seen: dict[str, object] = {}

    def fake(frame: object, *, interval_sec: int, once: bool, tick: object) -> int:
        seen.update(interval_sec=interval_sec, once=once)
        tick()  # type: ignore[operator]
        return 0

    monkeypatch.setattr(watch, "watch", fake)
    assert main(["watch", "--panels", "--once"]) == 0
    assert seen == {"interval_sec": 2, "once": True}
    [terminal] = terminals
    assert terminal.session == f"rota-{TARGET}"
    assert terminal.record == record_path(env.paths.root)
    return terminal


def test_watch_panels_opens_a_panel_for_a_running_task(
    env: Env, monkeypatch: pytest.MonkeyPatch, terminals: list[FakeTerminal]
) -> None:
    insert(env, state=TaskState.RUNNING)
    insert(env, "other-run", state=TaskState.RUNNING, target="other")
    insert(env, "no-log", state=TaskState.RUNNING)
    insert(env, "judged", state=TaskState.JUDGING)
    write(env.paths.logs / f"{TASK}.1.log")
    write(env.paths.logs / f"{TASK}.2.log")
    write(env.paths.logs / "judged.1.log")
    save_record(
        record_path(env.paths.root),
        PaneRecord(session=f"rota-{TARGET}", main_pane="%0", created=("%5",)),
    )
    terminal = run_panels_tick(env, monkeypatch, terminals, "%5")
    splits = [call for call in terminal.calls if call[0] == "split"]
    assert splits == [
        (
            "split",
            ["tail", "-F", str(env.paths.logs / f"{TASK}.2.log")],
            "%5",
            True,
            None,
        )
    ]
    assert watch.load_panel_map(env.paths.root / "panels.json") == {TASK: "%1"}


def test_watch_panels_anchor_is_none_for_an_unrecorded_pane(
    env: Env, monkeypatch: pytest.MonkeyPatch, terminals: list[FakeTerminal]
) -> None:
    insert(env, state=TaskState.RUNNING)
    write(env.paths.logs / f"{TASK}.1.log")
    save_record(
        record_path(env.paths.root),
        PaneRecord(session=f"rota-{TARGET}", main_pane="%0", created=("%5",)),
    )
    terminal = run_panels_tick(env, monkeypatch, terminals, "%9")
    splits = [call for call in terminal.calls if call[0] == "split"]
    assert [call[2] for call in splits] == [None]


def test_watch_panels_anchor_is_none_without_a_record(
    env: Env, monkeypatch: pytest.MonkeyPatch, terminals: list[FakeTerminal]
) -> None:
    insert(env, state=TaskState.RUNNING)
    write(env.paths.logs / f"{TASK}.1.log")
    terminal = run_panels_tick(env, monkeypatch, terminals, "%0")
    splits = [call for call in terminal.calls if call[0] == "split"]
    assert [call[2] for call in splits] == [None]


def test_watch_panels_accepts_the_main_pane_as_anchor(
    env: Env, monkeypatch: pytest.MonkeyPatch, terminals: list[FakeTerminal]
) -> None:
    insert(env, state=TaskState.RUNNING)
    write(env.paths.logs / f"{TASK}.1.log")
    save_record(
        record_path(env.paths.root),
        PaneRecord(session=f"rota-{TARGET}", main_pane="%0"),
    )
    terminal = run_panels_tick(env, monkeypatch, terminals, "%0")
    splits = [call for call in terminal.calls if call[0] == "split"]
    assert [call[2] for call in splits] == ["%0"]


# Kill


def make_running(env: Env, *, finished: bool = False) -> int:
    """Insert a running task with one run, finished or not, and no process."""
    config.ensure_target(env.rota_home, TARGET, "owner/sample")
    insert(env, state=TaskState.RUNNING)
    conn = connect(env)
    try:
        with store.transaction(conn):
            run_id = store.insert_run(
                conn,
                Run(
                    task_id=TASK,
                    attempt=1,
                    lane=Lane.B,
                    model="gpt-6.1-sol",
                    started_at="2026-01-01T00:00:00+00:00",
                ),
            )
        if finished:
            store.finish_run(
                conn,
                run_id,
                ended_at="2026-01-01T00:01:00+00:00",
                exit_code=0,
                outcome=Outcome.DONE,
                failure_reason=None,
            )
    finally:
        conn.close()
    return run_id


@pytest.fixture
def kill_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Record each kill_task call and run the real one with a short settle."""
    calls: list[dict[str, object]] = []
    real = lifecycle.kill_task

    def short(
        conn: sqlite3.Connection, task_id: str, **options: object
    ) -> lifecycle.KillReport:
        calls.append({"task_id": task_id, **options})
        return real(conn, task_id, **{**options, "settle_sec": 0.2, "poll_sec": 0.05})

    monkeypatch.setattr(lifecycle, "kill_task", short)
    return calls


def test_kill_ends_a_run_without_a_runner_and_reports_the_abort(
    rota: Call,
    env: Env,
    kill_calls: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_running(env)
    # Kill reads no target configuration and issues no token.
    monkeypatch.delenv("ROTA_HUB")

    def no_token(*args: object, **kwargs: object) -> str:
        raise AssertionError("kill must not issue a token")

    monkeypatch.setattr(credentials, "issue_token", no_token)
    code, data = rota("kill", TASK)
    assert code == 0, data
    assert data == {
        "ok": True,
        "task_id": TASK,
        "state": "judging",
        "outcome": "FAILED",
        "failure_reason": "aborted",
        "finished_by": "kill",
        "signalled": False,
    }
    assert state_of(env) == TaskState.JUDGING
    report = json.loads(
        (env.paths.results / f"{TASK}.json").read_text(encoding="utf-8")
    )
    assert (report["status"], report["failure_reason"]) == ("FAILED", "aborted")
    assert todo_state(env) == "judging"
    # The command passes exactly the paths and the environment, no timing options.
    assert len(kill_calls) == 1
    call = kill_calls[0]
    assert set(call) == {"task_id", "paths", "environ"}
    assert call["task_id"] == TASK
    assert call["paths"] == env.paths
    assert call["environ"] is os.environ


def test_kill_reports_what_the_runner_recorded(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_running(env)

    def runner_won(
        conn: sqlite3.Connection, task_id: str, **options: object
    ) -> lifecycle.KillReport:
        return lifecycle.KillReport(
            task_id=task_id,
            state=TaskState.JUDGING,
            outcome=Outcome.DONE,
            failure_reason=None,
            finished_by="runner",
            signalled=True,
        )

    monkeypatch.setattr(lifecycle, "kill_task", runner_won)
    code, data = rota("kill", TASK, unchecked=True)
    assert code == 0, data
    assert data == {
        "ok": True,
        "task_id": TASK,
        "state": "judging",
        "outcome": "DONE",
        "failure_reason": None,
        "finished_by": "runner",
        "signalled": True,
    }


def test_kill_passes_the_failure_reason_as_text(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_running(env)

    def timed_out(
        conn: sqlite3.Connection, task_id: str, **options: object
    ) -> lifecycle.KillReport:
        return lifecycle.KillReport(
            task_id=task_id,
            state=TaskState.JUDGING,
            outcome=Outcome.FAILED,
            failure_reason=FailureReason.TIMEOUT,
            finished_by="runner",
            signalled=False,
        )

    monkeypatch.setattr(lifecycle, "kill_task", timed_out)
    code, data = rota("kill", TASK, unchecked=True)
    assert code == 0, data
    assert (data["outcome"], data["failure_reason"]) == ("FAILED", "timeout")


def test_kill_refuses_a_task_that_is_not_running(
    rota: Call, env: Env, kill_calls: list[dict[str, object]]
) -> None:
    config.ensure_target(env.rota_home, TARGET, "owner/sample")
    insert(env, state=TaskState.JUDGING)
    assert_error(rota("kill", TASK, unchecked=True), USAGE, "refused")
    assert state_of(env) == TaskState.JUDGING
    assert todo_state(env) == "judging"


def test_kill_refuses_a_running_task_whose_run_finished(
    rota: Call, env: Env, kill_calls: list[dict[str, object]]
) -> None:
    run_id = make_running(env, finished=True)
    assert_error(rota("kill", TASK, unchecked=True), USAGE, "refused")
    assert state_of(env) == TaskState.RUNNING
    conn = connect(env)
    try:
        run = store.get_run(conn, run_id)
    finally:
        conn.close()
    assert run is not None and run.kill_requested_at is None
    assert not (env.paths.results / f"{TASK}.json").exists()


def test_kill_refuses_an_unknown_task(
    rota: Call, env: Env, kill_calls: list[dict[str, object]]
) -> None:
    assert_error(rota("kill", "missing", unchecked=True), USAGE, "refused")
    assert kill_calls == []


def test_kill_refuses_a_task_of_another_session_target(
    rota: Call,
    env: Env,
    kill_calls: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_running(env)
    monkeypatch.setenv("ROTA_TARGET", "other")
    assert_error(rota("kill", TASK, unchecked=True), USAGE, "refused")
    assert kill_calls == []
    assert state_of(env) == TaskState.RUNNING


# doctor

TOPIC = "abcdefghijklmnopqrstuvwxyz012345"
NO_REPORT = {"checks": [], "killed": [], "paused": [], "errors": [], "gc": None}


def fake_doctor(
    monkeypatch: pytest.MonkeyPatch, report: DoctorReport | None = None
) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def run(conn: sqlite3.Connection, **kwargs: object) -> DoctorReport:
        calls.append(kwargs)
        return DoctorReport() if report is None else report

    monkeypatch.setattr(doctor, "run_doctor", run)
    return calls


@pytest.mark.usefixtures("target")
def test_doctor_hands_over_settings_targets_and_thresholds(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(env.rota_home / "config", "[doctor]\ndisk_warn_gb = 20\ndisk_fail_gb = 5\n")
    calls = fake_doctor(monkeypatch)
    assert rota("doctor") == (0, {"ok": True, "schema_version": 1, **NO_REPORT})
    [call] = calls
    settings = call["settings"]
    assert isinstance(settings, config.Config)
    assert settings.disk_warn_gb == 20
    assert list(call["targets"]) == [TARGET]  # type: ignore[call-overload]
    assert call["rota_home"] == env.rota_home
    assert call["home"] == env.home
    assert call["environ"] is os.environ
    assert call["hub"] == env.hub
    assert call["disk_warn_gb"] == 20
    assert call["disk_fail_gb"] == 5
    assert call["terminal"] is cli_module._terminal
    now = call["now"]
    assert isinstance(now, datetime)
    assert now.utcoffset() is not None


@pytest.mark.usefixtures("target")
def test_doctor_uses_the_default_thresholds(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_doctor(monkeypatch)
    assert rota("doctor")[0] == 0
    assert (calls[0]["disk_warn_gb"], calls[0]["disk_fail_gb"]) == (10, 2)


def test_doctor_needs_the_hub(rota: Call, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake_doctor(monkeypatch)
    monkeypatch.delenv("ROTA_HUB")
    assert_error(rota("doctor"), USAGE, "usage")
    assert calls == []


@pytest.mark.usefixtures("target")
def test_doctor_refuses_an_invalid_threshold(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_doctor(monkeypatch)
    write(env.rota_home / "config", "[doctor]\ndisk_warn_gb = 0\n")
    assert_error(rota("doctor"), USAGE, "refused")
    assert calls == []


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize("value", ["relative/tailscale", "./tailscale", "", "   "])
def test_doctor_refuses_a_tailscale_path_that_is_not_absolute(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    calls = fake_doctor(monkeypatch)
    write(env.rota_home / "config", f'[doctor]\ntailscale = "{value}"\n')
    assert_error(rota("doctor"), USAGE, "refused")
    assert calls == []


@pytest.mark.usefixtures("target")
def test_a_missing_tailscale_file_only_warns_on_network(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is not checked in config: the check itself reports it, with exit 0.

    No agents.json exists, so agent_versions fails with no_record and pauses dispatch.
    """
    tools = env.home / "tools"
    claude = add_script(tools / "claude", output='{"loggedIn": true}')
    codex = add_script(tools / "codex")
    add_token_script(env)
    write(
        env.rota_home / "config",
        f'[agents]\nclaude = "{claude}"\ncodex = "{codex}"\n'
        "[doctor]\ndisk_warn_gb = 1\ndisk_fail_gb = 1\n"
        f'tailscale = "{tools / "no-such-tailscale"}"\n',
    )
    write_fresh_latest(env)
    code, data = rota("doctor")
    assert code == 0, data
    levels = {
        check["item"]: (check["level"], check["detail"])
        for check in data["checks"]  # type: ignore[attr-defined]
    }
    assert levels["network"] == ("warn", "FileNotFoundError")
    assert levels["codex_auth"] == ("ok", None)
    assert levels["agent_versions"] == ("fail", "claude=no_record,codex=no_record")
    assert levels["agent_latest"] == ("ok", "claude=no_record,codex=no_record")
    assert data["paused"] == ["agent_unverified"]
    assert data["errors"] == []


@pytest.mark.usefixtures("target")
def test_doctor_checks_every_target_inside_a_session(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = fake_doctor(monkeypatch)
    monkeypatch.setenv("ROTA_TARGET", "other")
    assert rota("doctor")[0] == 0
    assert list(calls[0]["targets"]) == [TARGET]  # type: ignore[call-overload]


@pytest.mark.usefixtures("target")
def test_a_failing_check_is_not_a_doctor_failure(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = DoctorCheck(
        target="", item="codex_auth", level=CheckLevel.FAIL, detail="exit=1", at="t"
    )
    fake_doctor(monkeypatch, DoctorReport(checks=(check,), paused=("codex_auth",)))
    code, data = rota("doctor")
    assert code == 0, data
    assert data["ok"] is True
    assert data["paused"] == ["codex_auth"]
    assert data["checks"] == [
        {
            "target": "",
            "item": "codex_auth",
            "level": "fail",
            "detail": "exit=1",
            "at": "t",
        }
    ]


@pytest.mark.usefixtures("target")
def test_an_error_inside_doctor_exits_70_and_keeps_the_report(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = DoctorCheck(
        target="", item="network", level=CheckLevel.OK, detail=None, at="t"
    )
    fake_doctor(monkeypatch, DoctorReport(checks=(check,), errors=("disk OSError",)))
    result = rota("doctor")
    assert_error(result, INTERNAL, "internal")
    assert result[1]["errors"] == ["disk OSError"]
    assert len(result[1]["checks"]) == 1  # type: ignore[arg-type]


@pytest.mark.usefixtures("target")
def test_doctor_output_is_redacted(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(env.rota_home / "config", f'[notify]\nmethod = "ntfy"\ntopic = "{TOPIC}"\n')
    fake_doctor(monkeypatch, DoctorReport(paused=(TOPIC,)))
    code, data = rota("doctor")
    assert code == 0, data
    assert TOPIC not in json.dumps(data)


@pytest.mark.usefixtures("target")
def test_doctor_refreshes_todo_only_after_a_kill(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.ensure_target(env.rota_home, TARGET, "owner/sample")
    insert(env)
    fake_doctor(monkeypatch)
    assert rota("doctor")[0] == 0
    assert not env.paths.todo.exists()
    fake_doctor(monkeypatch, DoctorReport(killed=(TASK,)))
    assert rota("doctor")[0] == 0
    assert TASK in env.paths.todo.read_text(encoding="utf-8")


def healthy_run(argv: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], 0, "{}", "")


@pytest.mark.usefixtures("target")
def test_a_real_doctor_kill_moves_the_task_and_refreshes_todo(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_running(env)
    real = doctor.run_doctor
    fast_kill = functools.partial(
        lifecycle.kill_task, settle_sec=0, grace_sec=0, poll_sec=0
    )

    def run(conn: sqlite3.Connection, **kwargs: object) -> DoctorReport:
        return real(
            conn,
            run=healthy_run,
            free_bytes=lambda path: 50 * 10**9,
            kill=fast_kill,
            check_latest=lambda **_: (CheckLevel.OK, None),
            **kwargs,  # type: ignore[arg-type]
        )

    monkeypatch.setattr(doctor, "run_doctor", run)
    code, data = rota("doctor")
    assert code == 0, data
    assert data["killed"] == [TASK]
    assert state_of(env) is TaskState.JUDGING
    assert "judging" in env.paths.todo.read_text(encoding="utf-8")


def write_fresh_latest(env: Env) -> None:
    """A fresh latest.json keeps doctor agent_latest off the network and the pins."""
    write(
        env.rota_home / "latest.json",
        json.dumps(
            {
                "format": 1,
                "checked_at": datetime.now(UTC).isoformat(),
                "agents": {
                    "claude": {"latest": "2.1.330", "error": None},
                    "codex": {"latest": None, "error": "fetch"},
                },
            }
        ),
    )


def add_script(path: Path, *, output: str = "", code: int = 0) -> Path:
    write(path, f"#!/bin/sh\nprintf '%s' '{output}'\nexit {code}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.mark.usefixtures("target")
def test_a_real_doctor_pass_pauses_dispatch_until_the_login_returns(
    rota: Call, env: Env
) -> None:
    """Commands run for real through config paths; only the disk limits are lowered.

    No agents.json exists, so agent_versions fails and agent_unverified stays paused.
    """
    tools = env.home / "tools"
    claude = add_script(tools / "claude", output='{"loggedIn": true}')
    codex = add_script(tools / "codex", code=1)
    tailscale = add_script(
        tools / "tailscale",
        output='{"BackendState": "Running", "Self": {"Online": true}}',
    )
    add_token_script(env)
    write(
        env.rota_home / "config",
        f'[agents]\nclaude = "{claude}"\ncodex = "{codex}"\n'
        f'[doctor]\ndisk_warn_gb = 1\ndisk_fail_gb = 1\ntailscale = "{tailscale}"\n',
    )
    write_fresh_latest(env)

    code, data = rota("doctor")
    assert code == 0, data
    assert contract_errors("doctor", data) == []
    levels = {check["item"]: check["level"] for check in data["checks"]}  # type: ignore[attr-defined]
    assert levels == {
        "claude_auth": "ok",
        "codex_auth": "fail",
        "github_app": "ok",
        "disk": "ok",
        "network": "ok",
        "agent_versions": "fail",
        "agent_latest": "ok",
    }
    details = {check["item"]: check["detail"] for check in data["checks"]}  # type: ignore[attr-defined]
    assert details["agent_latest"] == "claude=no_record,codex=no_record"
    assert data["paused"] == ["agent_unverified", "codex_auth"]
    assert TOKEN not in json.dumps(data)
    assert rota("next")[1]["paused"] == ["agent_unverified", "codex_auth"]
    pauses = rota("status")[1]["paused"]
    assert [(pause["reason"], pause["note"]) for pause in pauses] == [  # type: ignore[union-attr,index]
        ("agent_unverified", "claude=no_record,codex=no_record"),
        ("codex_auth", "exit=1"),
    ]

    add_script(codex)
    code, data = rota("doctor")
    assert code == 0, data
    assert data["paused"] == ["agent_unverified"]
    assert rota("next")[1]["paused"] == ["agent_unverified"]
    assert [p["reason"] for p in rota("status")[1]["paused"]] == ["agent_unverified"]  # type: ignore[union-attr,index]


# gc


def fake_collect(
    monkeypatch: pytest.MonkeyPatch, report: GcReport | None = None
) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def collect(conn: sqlite3.Connection, **kwargs: object) -> GcReport:
        calls.append(kwargs)
        return GcReport(dry_run=False) if report is None else report

    monkeypatch.setattr(gc, "collect", collect)
    return calls


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("args", "dry_run"), [((), False), (("--dry-run",), True)], ids=["real", "dry"]
)
def test_gc_hands_over_targets_and_retention(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
    dry_run: bool,
) -> None:
    write(env.rota_home / "config", "retention_days = 7\n")
    report = GcReport(dry_run=dry_run, removed_files=("sample/logs/a.1.log",))
    calls = fake_collect(monkeypatch, report)
    code, data = rota("gc", *args)
    assert code == 0, data
    assert data["ok"] is True
    assert data["dry_run"] is dry_run
    assert data["removed_files"] == ["sample/logs/a.1.log"]
    [call] = calls
    assert list(call["targets"]) == [TARGET]  # type: ignore[call-overload]
    assert call["rota_home"] == env.rota_home
    assert call["retention_days"] == 7
    assert call["dry_run"] is dry_run
    now = call["now"]
    assert isinstance(now, datetime)
    assert now.utcoffset() is not None


def test_gc_needs_the_hub(rota: Call, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake_collect(monkeypatch)
    monkeypatch.delenv("ROTA_HUB")
    assert_error(rota("gc"), USAGE, "usage")
    assert calls == []


@pytest.mark.usefixtures("target")
def test_a_gc_error_exits_70_and_keeps_the_report(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_collect(monkeypatch, GcReport(dry_run=False, errors=("sample OSError",)))
    result = rota("gc")
    assert_error(result, INTERNAL, "internal")
    assert result[1]["errors"] == ["sample OSError"]


@pytest.mark.usefixtures("target")
def test_a_real_gc_dry_run_finds_nothing_on_a_new_home(rota: Call) -> None:
    code, data = rota("gc", "--dry-run")
    assert code == 0, data
    assert data["dry_run"] is True
    assert data["removed_files"] == []
    assert data["errors"] == []


# service


ROTA_BIN = "/abs/tool/rota"
TMUX_BIN = "/abs/ports/tmux"
UV_BIN = "/abs/ports/uv"


class Services:
    """Replaces every service function, so no test reaches launchctl or tmux."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
        self.install = ServiceReport(ok=True, done=service.LABELS)
        self.uninstall = ServiceReport(ok=True, done=service.LABELS)
        self.restore = RestoreReport(opened=(TARGET,))
        self.found: dict[str, str | None] = {
            "rota": ROTA_BIN,
            "tmux": TMUX_BIN,
            "uv": UV_BIN,
        }
        self.lookups: list[str] = []

    def which(self, name: str, *args: object, **kwargs: object) -> str | None:
        self.lookups.append(name)
        return self.found[name]


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> Services:
    fake = Services()

    def recorder(name: str) -> Callable[..., object]:
        def call(*args: object, **kwargs: object) -> object:
            fake.calls.append((name, args, kwargs))
            return getattr(fake, name)

        return call

    for name in ("install", "uninstall", "restore"):
        monkeypatch.setattr(service, name, recorder(name))
    monkeypatch.setattr(shutil, "which", fake.which)
    return fake


def test_service_install_hands_over_absolute_paths(
    rota: Call, env: Env, services: Services
) -> None:
    code, data = rota("service", "install")
    assert code == 0, data
    assert data == {
        "ok": True,
        "done": list(service.LABELS),
        "failed": [],
    }
    assert services.calls == [
        (
            "install",
            (),
            {
                "rota": Path(ROTA_BIN),
                "tmux": Path(TMUX_BIN),
                "uv": Path(UV_BIN),
                "hub": env.hub,
                "home": env.home,
                "rota_home": env.rota_home,
                "uid": os.getuid(),
                "custom_rota_home": True,
            },
        )
    ]
    assert not config.state_db_path(env.rota_home).exists()


@pytest.mark.parametrize("found", [None, "uv"])
def test_service_install_passes_no_uv_unless_it_is_absolute(
    rota: Call, services: Services, found: str | None
) -> None:
    services.found["uv"] = found
    code, data = rota("service", "install")
    assert code == 0, data
    assert services.calls[0][2]["uv"] is None


def test_service_install_marks_the_default_home_as_not_custom(
    rota: Call, env: Env, services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROTA_HOME")
    monkeypatch.delenv("ROTA_FAKE_AGENTS")
    code, data = rota("service", "install")
    assert code == 0, data
    assert services.calls[0][2]["custom_rota_home"] is False
    assert services.calls[0][2]["rota_home"] == env.home / ".rota"


@pytest.mark.parametrize("command", ["install", "restore"])
def test_service_commands_that_read_the_hub_need_it(
    rota: Call,
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    monkeypatch.delenv("ROTA_HUB")
    assert_error(rota("service", command), USAGE, "usage")
    assert services.calls == []


def test_service_uninstall_needs_neither_the_hub_nor_a_lookup(
    rota: Call, env: Env, services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROTA_HUB")
    code, data = rota("service", "uninstall")
    assert code == 0, data
    assert services.calls == [("uninstall", (), {"home": env.home, "uid": os.getuid()})]
    assert services.lookups == []


@pytest.mark.usefixtures("target")
def test_service_restore_hands_over_targets_and_terminal(
    rota: Call, env: Env, services: Services
) -> None:
    code, data = rota("service", "restore")
    assert code == 0, data
    assert data == {
        "ok": True,
        "opened": [TARGET],
        "already_open": [],
        "failed": [],
    }
    [(name, args, kwargs)] = services.calls
    assert name == "restore"
    assert [list(args[0])] == [[TARGET]]  # type: ignore[call-overload]
    assert kwargs == {
        "rota": Path(ROTA_BIN),
        "rota_home": env.rota_home,
        "terminal": cli_module._terminal,
    }
    assert services.lookups == ["rota"]
    assert not config.state_db_path(env.rota_home).exists()


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("command", "name", "value"),
    [
        ("install", "rota", None),
        ("install", "tmux", None),
        ("install", "rota", "relative/rota"),
        ("install", "tmux", "relative/tmux"),
        ("restore", "rota", None),
        ("restore", "rota", "relative/rota"),
    ],
)
def test_service_refuses_a_program_it_cannot_locate(
    rota: Call, services: Services, command: str, name: str, value: str | None
) -> None:
    services.found[name] = value
    assert_error(rota("service", command), USAGE, "refused")
    assert services.calls == []


def test_a_located_path_is_not_resolved(
    rota: Call, env: Env, services: Services, tmp_path: Path
) -> None:
    real = tmp_path / "real-rota"
    write(real)
    link = tmp_path / "link-rota"
    link.symlink_to(real)
    services.found["rota"] = str(link)
    assert rota("service", "install")[0] == 0
    assert services.calls[0][2]["rota"] == link


@pytest.mark.parametrize("command", ["install", "uninstall"])
def test_a_failed_service_change_exits_20_with_the_report(
    rota: Call, services: Services, command: str
) -> None:
    failed = ServiceReport(
        ok=False, done=("rota.session",), failed=("rota.doctor bootstrap exit=5",)
    )
    setattr(services, command, failed)
    result = rota("service", command)
    assert_error(result, 20, "service_failed")
    assert result[1]["done"] == ["rota.session"]
    assert result[1]["failed"] == ["rota.doctor bootstrap exit=5"]


@pytest.mark.usefixtures("target")
def test_a_failed_restore_exits_20_with_the_report(
    rota: Call, services: Services
) -> None:
    services.restore = RestoreReport(opened=("a",), failed=("b unavailable",))
    result = rota("service", "restore")
    assert_error(result, 20, "service_failed")
    assert result[1]["opened"] == ["a"]
    assert result[1]["failed"] == ["b unavailable"]


def test_service_without_a_subcommand_is_a_usage_error(
    rota: Call, services: Services
) -> None:
    assert_error(rota("service"), USAGE, "usage")
    assert services.calls == []


# Pause reasons


def add_pauses(env: Env, *reasons: str) -> None:
    conn = connect(env)
    try:
        for reason in reasons:
            store.add_pause(conn, reason, since="2026-11-09T00:00:00+00:00", note="n")
    finally:
        conn.close()


def test_next_reports_pause_reasons_in_any_session(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_pauses(env, "disk", "claude_auth")
    assert rota("next")[1]["paused"] == ["claude_auth", "disk"]
    monkeypatch.setenv("ROTA_TARGET", "other")
    assert rota("next")[1]["paused"] == ["claude_auth", "disk"]


def test_status_reports_pause_reasons_in_any_session(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_pauses(env, "disk")
    expected = [{"reason": "disk", "since": "2026-11-09T00:00:00+00:00", "note": "n"}]
    assert rota("status")[1]["paused"] == expected
    monkeypatch.setenv("ROTA_TARGET", "other")
    assert rota("status")[1]["paused"] == expected


def test_status_human_starts_with_the_pause_reasons(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    insert(env)
    add_pauses(env, "disk", "claude_auth")
    assert main(["status", "--human"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "새 배분 중단: claude_auth, disk"
    assert lines[1].startswith(f"{TASK} pr_open")


# rota open reusing a session


@pytest.mark.usefixtures("openable")
@pytest.mark.parametrize(
    "status",
    [status for status in MainPaneStatus if status is not MainPaneStatus.ALIVE],
)
def test_open_warns_when_the_existing_main_pane_is_not_alive(
    rota: Call, terminals: Terminals, status: MainPaneStatus
) -> None:
    open_options(terminals)["exists"] = True
    terminals.pane_status = status
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["opened"] is False
    assert data["warnings"] == [f"기존 세션의 메인 창 상태: {status.value}"]
    assert [call[0] for call in terminals[0].calls] == [
        "has_session",
        "main_pane_status",
    ]


@pytest.mark.usefixtures("openable")
def test_open_adds_the_pane_warning_after_the_others(
    rota: Call, repo: Path, terminals: Terminals
) -> None:
    open_options(terminals)["exists"] = True
    terminals.pane_status = MainPaneStatus.PANE_DEAD
    write(repo / "scratch.txt")
    data = rota("open", TARGET)[1]
    warnings = data["warnings"]
    assert isinstance(warnings, list) and len(warnings) == 2
    assert warnings[1] == "기존 세션의 메인 창 상태: pane_dead"


@pytest.mark.usefixtures("openable")
def test_open_output_is_redacted(
    rota: Call,
    env: Env,
    terminals: Terminals,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(
        env.rota_home / "config",
        f'[agents]\nclaude = "{CLAUDE_BIN}"\n'
        f'[notify]\nmethod = "ntfy"\ntopic = "{TOPIC}"\n',
    )
    fake_current(monkeypatch, CurrentCheck("mismatch", TOPIC, "2.1.319"))
    fake_send(monkeypatch)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert TOPIC not in json.dumps(data, ensure_ascii=False)
    assert data["warnings"]


# [gate] timeout_min


def set_gate_limit(env: Env, minutes: object) -> None:
    write(config.config_path(env.rota_home), f"[gate]\ntimeout_min = {minutes}\n")


def record_gate_limits(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    limits: list[object] = []
    original = gate.run_command

    def spy(command: str, worktree: Path, log_path: Path, **kwargs: object) -> object:
        limits.append(kwargs.get("timeout_sec"))
        return original(command, worktree, log_path, **kwargs)

    monkeypatch.setattr(gate, "run_command", spy)
    return limits


@pytest.mark.usefixtures("target")
def test_gate_uses_the_configured_limit(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(rota, env)
    set_gate_limit(env, 45)
    limits = record_gate_limits(monkeypatch)
    code, data = rota("gate", TASK)
    assert code == 0, data
    assert limits
    assert set(limits) == {45 * 60}


@pytest.mark.usefixtures("target")
def test_gate_uses_thirty_minutes_without_a_setting(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(rota, env)
    limits = record_gate_limits(monkeypatch)
    code, data = rota("gate", TASK)
    assert code == 0, data
    assert limits
    assert set(limits) == {config.GATE_TIMEOUT_DEFAULT_MIN * 60}


@pytest.mark.usefixtures("target")
def test_prepare_keeps_the_default_setup_limit(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Setup is no gate: [gate] timeout_min does not change its 30 minutes."""
    set_gate_limit(env, 45)
    limits = record_gate_limits(monkeypatch)
    prepare(rota, env)
    assert limits == [None]
    assert gate.COMMAND_TIMEOUT_SEC == 30 * 60


@pytest.mark.parametrize("minutes", [0, 121, "true", '"30"'])
@pytest.mark.usefixtures("target")
def test_gate_refuses_an_invalid_limit_without_running(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, minutes: object
) -> None:
    judge(rota, env)
    set_gate_limit(env, minutes)
    limits = record_gate_limits(monkeypatch)
    assert_error(rota("gate", TASK, unchecked=True), USAGE, "refused")
    assert limits == []
    assert state_of(env) is TaskState.JUDGING


@pytest.mark.usefixtures("target")
def test_pr_passes_the_configured_limit(
    rota: Call, env: Env, pr_calls: list[dict[str, object]]
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    set_gate_limit(env, 50)
    code, data = rota("pr", TASK)
    assert code == 0, data
    assert pr_calls[1].get("timeout_sec") == 50 * 60


@pytest.mark.usefixtures("target")
def test_pr_passes_the_default_limit_without_a_setting(
    rota: Call, env: Env, pr_calls: list[dict[str, object]]
) -> None:
    make_ready(rota, env)
    add_token_script(env)
    code, data = rota("pr", TASK)
    assert code == 0, data
    assert pr_calls[1].get("timeout_sec") == config.GATE_TIMEOUT_DEFAULT_MIN * 60


@pytest.mark.usefixtures("target")
def test_update_passes_the_configured_limit(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare(rota, env)
    add_token_script(env)
    set_gate_limit(env, 120)
    calls: list[dict[str, object]] = []

    def fake(conn: object, spec: object, target: object, **kwargs: object) -> object:
        calls.append(kwargs)
        return UpdateReport(
            state=TaskState.PR_OPEN,
            gates=GateReport(
                passed=True, gates={"G1": GateStatus.PASSED}, log_path="log"
            ),
        )

    monkeypatch.setattr(prflow, "update_pull_request", fake)
    result = rota("update", TASK, unchecked=True)
    assert result[0] == 0, result
    assert calls[0].get("timeout_sec") == 120 * 60


# rota sandbox run


@pytest.fixture
def checked(repo: Path, env: Env, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A linked worktree like the main agent's harness or combined worktree."""
    path = env.home / "checked"
    git(repo, "worktree", "add", "-q", "--detach", str(path))
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    return path


def sandbox_run(rota: Call, *args: str) -> tuple[int, dict[str, object]]:
    return rota("sandbox", "run", *args)


def test_sandbox_run_passes_a_passing_command(
    rota: Call, env: Env, checked: Path
) -> None:
    code, data = sandbox_run(
        rota, "--dir", str(checked), "--", sys.executable, "-c", "print('ran it')"
    )
    assert code == 0, data
    assert data["ok"] is True
    assert data["exit_code"] == 0
    assert data["changed"] == []
    log = Path(str(data["log_path"]))
    assert log.parent == env.paths.logs
    assert re.fullmatch(r"sandbox-run\.\d{8}T\d{6}Z\.\d+\.log", log.name)
    assert "ran it" in log.read_text(encoding="utf-8")


def test_sandbox_run_reports_a_failing_command(rota: Call, checked: Path) -> None:
    result = sandbox_run(
        rota, "--dir", str(checked), "--", sys.executable, "-c", "raise SystemExit(4)"
    )
    assert_error(result, 20, "command_failed")
    assert result[1]["exit_code"] == 4
    assert result[1]["changed"] == []
    assert Path(str(result[1]["log_path"])).is_file()


def test_sandbox_run_fails_on_a_change_with_paths_only(
    rota: Call, checked: Path
) -> None:
    code = "open('src/app.py', 'a').write('contents-that-must-not-leak')"
    result = sandbox_run(rota, "--dir", str(checked), "--", sys.executable, "-c", code)
    assert_error(result, 20, "worktree_changed")
    assert result[1]["changed"] == ["src/app.py"]
    assert result[1]["message"] == gate.CHANGED_DETAIL + "src/app.py"
    assert result[1]["exit_code"] == 0
    assert "must-not-leak" not in json.dumps(result[1], ensure_ascii=False)


def test_sandbox_run_fails_closed_without_the_sandbox(
    rota: Call, checked: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "SANDBOX_EXEC", str(tmp_path / "missing" / "sx"))
    marker = tmp_path / "ran"
    result = sandbox_run(rota, "--dir", str(checked), "--", "touch", str(marker))
    assert_error(result, 20, "sandbox_failed")
    assert result[1]["exit_code"] is None
    assert not marker.exists()


def test_sandbox_run_uses_the_current_directory_by_default(
    rota: Call, checked: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "cwd.txt"
    monkeypatch.chdir(checked)
    script = "import os, sys; open(sys.argv[1], 'w').write(os.getcwd())"
    code, data = sandbox_run(rota, "--", sys.executable, "-c", script, str(out))
    assert code == 0, data
    assert Path(out.read_text(encoding="utf-8")).resolve() == checked.resolve()


def test_sandbox_run_resolves_a_relative_dir(
    rota: Call, checked: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "cwd.txt"
    monkeypatch.chdir(checked.parent)
    script = "import os, sys; open(sys.argv[1], 'w').write(os.getcwd())"
    code, data = sandbox_run(
        rota, "--dir", checked.name, "--", sys.executable, "-c", script, str(out)
    )
    assert code == 0, data
    assert Path(out.read_text(encoding="utf-8")).resolve() == checked.resolve()


def test_sandbox_run_passes_the_configured_limit(
    rota: Call, env: Env, checked: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_gate_limit(env, 40)
    limits: list[object] = []
    original = gate.run_sandboxed

    def spy(argv: object, worktree: Path, log_path: Path, **kwargs: object) -> object:
        limits.append(kwargs.get("timeout_sec"))
        return original(argv, worktree, log_path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gate, "run_sandboxed", spy)
    code, data = sandbox_run(rota, "--dir", str(checked), "--", "true")
    assert code == 0, data
    assert limits == [40 * 60]


def test_sandbox_run_uses_thirty_minutes_without_a_setting(
    rota: Call, checked: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits = record_gate_limits(monkeypatch)
    code, data = sandbox_run(rota, "--dir", str(checked), "--", "true")
    assert code == 0, data
    assert limits == [config.GATE_TIMEOUT_DEFAULT_MIN * 60]


def test_sandbox_run_refuses_an_invalid_limit_without_running(
    rota: Call, env: Env, checked: Path, tmp_path: Path
) -> None:
    set_gate_limit(env, 0)
    marker = tmp_path / "ran"
    result = sandbox_run(rota, "--dir", str(checked), "--", "touch", str(marker))
    assert_error(result, USAGE, "refused")
    assert not marker.exists()


def test_sandbox_run_needs_a_command(rota: Call, checked: Path) -> None:
    assert_error(sandbox_run(rota, "--dir", str(checked), "--"), USAGE, "usage")
    assert_error(sandbox_run(rota, "--dir", str(checked)), USAGE, "usage")


def test_sandbox_run_needs_a_target(
    rota: Call, checked: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROTA_TARGET")
    marker = tmp_path / "ran"
    result = sandbox_run(rota, "--dir", str(checked), "--", "touch", str(marker))
    assert_error(result, USAGE, "usage")
    assert not marker.exists()


def test_sandbox_run_does_not_need_the_hub(
    rota: Call, checked: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROTA_HUB")
    code, data = sandbox_run(rota, "--dir", str(checked), "--", "true")
    assert code == 0, data


def test_sandbox_run_refuses_a_directory_that_is_not_a_linked_worktree(
    rota: Call, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    marker = tmp_path / "ran"
    plain = tmp_path / "plain"
    plain.mkdir()
    for directory in (repo, plain):
        result = sandbox_run(rota, "--dir", str(directory), "--", "touch", str(marker))
        assert_error(result, USAGE, "refused")
    assert not marker.exists()


def test_sandbox_run_does_not_touch_the_state_database(
    rota: Call, env: Env, checked: Path
) -> None:
    code, data = sandbox_run(rota, "--dir", str(checked), "--", "true")
    assert code == 0, data
    assert not config.state_db_path(env.rota_home).exists()
    assert not env.paths.todo.exists()


# _start_selfcheck (m-selfcheck-cli)


def test_start_selfcheck_spawns_a_detached_rota(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def popen(argv: list[str], **kwargs: object) -> object:
        calls.append((list(argv), kwargs))
        return object()

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(cli_module, "_which_absolute", lambda name: Path("/abs/rota"))
    env.rota_home.mkdir(parents=True, exist_ok=True)
    cli_module._start_selfcheck(env.rota_home, env.hub)
    [(argv, kwargs)] = calls
    assert argv == ["/abs/rota", "selfcheck"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.STDOUT
    assert kwargs["start_new_session"] is True
    log = kwargs["stdout"]
    assert Path(log.name) == env.rota_home / "selfcheck.log"  # type: ignore[attr-defined]
    assert "a" in log.mode  # type: ignore[attr-defined]
    assert log.closed  # type: ignore[attr-defined]
    environ = kwargs["env"]
    assert isinstance(environ, dict)
    assert environ["ROTA_HUB"] == str(env.hub)
    assert environ["ROTA_HOME"] == str(env.rota_home)
    assert environ["HOME"] == str(env.home)


def test_start_selfcheck_appends_to_the_log(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kwargs: object())
    monkeypatch.setattr(cli_module, "_which_absolute", lambda name: Path("/abs/rota"))
    write(env.rota_home / "selfcheck.log", "earlier\n")
    cli_module._start_selfcheck(env.rota_home, env.hub)
    assert (env.rota_home / "selfcheck.log").read_text(encoding="utf-8") == "earlier\n"


# rota selfcheck (m-selfcheck-cli)

CLAUDE_REPORT = ClaudeReport(
    "up_to_date", "latest", "2.1.319", "2.1.319", None, (), (), False, None
)


CODEX_REPORT = CodexReport(
    "not_automated", None, "0.160.0", "0.171.0", "0.170.0", (), (), True, None
)


@pytest.fixture
def selfcheckable(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    write(env.rota_home / "config", AGENTS_CONFIG)
    fake_current(monkeypatch)
    fake_codex_current(monkeypatch)
    fake_run_codex(monkeypatch)


def fake_run_codex(
    monkeypatch: pytest.MonkeyPatch, report: CodexReport = CODEX_REPORT
) -> Recorder:
    recorder = Recorder(report)
    monkeypatch.setattr(selfcheck_codex, "run_codex", recorder)
    return recorder


def fake_run_claude(
    monkeypatch: pytest.MonkeyPatch, report: ClaudeReport = CLAUDE_REPORT
) -> Recorder:
    recorder = Recorder(report)
    monkeypatch.setattr(selfcheck, "run_claude", recorder)
    return recorder


def fake_switch(
    monkeypatch: pytest.MonkeyPatch, name: str, report: SwitchReport
) -> Recorder:
    recorder = Recorder(report)
    monkeypatch.setattr(selfcheck, name, recorder)
    return recorder


APPLIED = SwitchReport("applied", None, "2.1.326", "2.1.319", None, ("2.1.317",))
ROLLED_BACK = SwitchReport(
    "rolled_back", None, "2.1.319", "2.1.326", "claude@2.1.326", ()
)


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_runs_claude_and_checks_the_version(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = fake_run_claude(monkeypatch)
    code, data = rota("selfcheck")
    assert code == 0, data
    assert data == {
        "ok": True,
        "claude": CLAUDE_REPORT.to_json(),
        "codex": CODEX_REPORT.to_json(),
        "current": CURRENTS_OK,
        "paused": [],
    }
    [call] = run
    assert call["args"] == ()
    assert (call["hub"], call["rota_home"], call["home"]) == (
        env.hub,
        env.rota_home,
        env.home,
    )
    assert isinstance(call["settings"], config.Config)
    assert call["settings"].claude_path == Path(CLAUDE_BIN)  # type: ignore[attr-defined]
    now = call["now"]
    assert isinstance(now, datetime) and now.utcoffset() is not None
    assert set(call) == {"args", "hub", "rota_home", "home", "settings", "now"}


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_reports_an_error_with_exit_20(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = ClaudeReport("error", "state", None, None, None, (), (), False, None)
    fake_run_claude(monkeypatch, report)
    code, data = rota("selfcheck")
    assert code == 20
    assert data["ok"] is False
    assert data["error"] == "selfcheck_error"
    assert data["message"] == "selfcheck를 완료하지 못했습니다."
    assert data["claude"] == report.to_json()
    assert data["codex"] == CODEX_REPORT.to_json()
    assert data["current"] == CURRENTS_OK


@pytest.mark.usefixtures("selfcheckable")
@pytest.mark.parametrize("status", ["busy", "unverified", "failed", "ready"])
def test_selfcheck_other_statuses_exit_zero(
    rota: Call, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    report = ClaudeReport(status, None, "2.1.319", None, None, (), (), False, None)
    fake_run_claude(monkeypatch, report)
    code, data = rota("selfcheck")
    assert code == 0, data
    assert data["claude"]["status"] == status  # type: ignore[index]


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_pauses_on_an_unverified_version_and_notifies_once(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_run_claude(monkeypatch)
    fake_current(monkeypatch, CurrentCheck("mismatch", "version", "2.1.319"))
    sent = fake_send(monkeypatch)
    code, data = rota("selfcheck")
    assert code == 0, data
    assert data["paused"] == ["agent_unverified"]
    assert pause_rows(env) == [("agent_unverified", "claude=mismatch:version")]
    rota("selfcheck")
    assert [(c["args"], c["target"]) for c in sent] == [
        (("agent_unverified",), "claude")
    ]


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_lifts_the_pause_after_bootstrap(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_run_claude(monkeypatch)
    fake_send(monkeypatch)
    fake_current(monkeypatch, CurrentCheck("no_record", None, None))
    assert rota("selfcheck")[1]["paused"] == ["agent_unverified"]
    fake_current(monkeypatch)
    assert rota("selfcheck")[1]["paused"] == []
    assert pause_rows(env) == []


def test_selfcheck_without_agent_paths_pauses_without_checking(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_run_claude(monkeypatch)
    fake_run_codex(monkeypatch)
    sent = fake_send(monkeypatch)
    current = fake_current(monkeypatch)
    codex_current = fake_codex_current(monkeypatch)
    code, data = rota("selfcheck")
    assert code == 0, data
    not_configured = {"status": "error", "reason": "not_configured", "version": None}
    assert data["current"] == {"claude": not_configured, "codex": not_configured}
    assert current == [] and codex_current == []
    assert pause_rows(env) == [
        (
            "agent_unverified",
            "claude=error:not_configured,codex=error:not_configured",
        )
    ]
    assert [(c["args"], c["target"]) for c in sent] == [
        (("agent_unverified",), "claude,codex")
    ]


def test_selfcheck_needs_the_hub(rota: Call, monkeypatch: pytest.MonkeyPatch) -> None:
    run = fake_run_claude(monkeypatch)
    codex = fake_run_codex(monkeypatch)
    monkeypatch.delenv("ROTA_HUB")
    assert_error(rota("selfcheck"), USAGE, "usage")
    assert run == [] and codex == []


@pytest.mark.usefixtures("selfcheckable")
@pytest.mark.parametrize("args", [("--apply",), ("--apply", "claude")])
def test_selfcheck_apply_switches_claude(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    apply = fake_switch(monkeypatch, "apply_claude", APPLIED)
    run = fake_run_claude(monkeypatch)
    codex = fake_run_codex(monkeypatch)
    code, data = rota("selfcheck", *args)
    assert code == 0, data
    assert data == {
        "ok": True,
        "switch": APPLIED.to_json(),
        "current": CURRENTS_OK,
        "paused": [],
    }
    [call] = apply
    assert set(call) == {"args", "hub", "rota_home", "home", "now"}
    assert (call["args"], call["hub"], call["rota_home"], call["home"]) == (
        (),
        env.hub,
        env.rota_home,
        env.home,
    )
    assert run == [] and codex == []


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_rollback_reports_the_hold_example(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollback = fake_switch(monkeypatch, "rollback_claude", ROLLED_BACK)
    code, data = rota("selfcheck", "--rollback", "claude")
    assert code == 0, data
    assert data["switch"] == ROLLED_BACK.to_json()
    assert data["current"] == CURRENTS_OK
    assert data["switch"]["hold"] == "claude@2.1.326"  # type: ignore[index]
    [call] = rollback
    assert set(call) == {"args", "rota_home", "home", "now"}
    assert (call["rota_home"], call["home"]) == (env.rota_home, env.home)


@pytest.mark.usefixtures("selfcheckable")
def test_a_switch_lifts_the_pause(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_run_claude(monkeypatch)
    fake_send(monkeypatch)
    fake_current(monkeypatch, CurrentCheck("mismatch", "path", "2.1.319"))
    rota("selfcheck")
    fake_current(monkeypatch)
    fake_switch(monkeypatch, "apply_claude", APPLIED)
    assert rota("selfcheck", "--apply")[1]["paused"] == []
    assert pause_rows(env) == []


@pytest.mark.usefixtures("selfcheckable")
@pytest.mark.parametrize(
    ("args", "name"),
    [(("--apply",), "apply_claude"), (("--rollback", "claude"), "rollback_claude")],
)
def test_a_refused_switch_exits_64_without_checking(
    rota: Call, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...], name: str
) -> None:
    report = SwitchReport("refused", "link", "2.1.319", None, None, ())
    fake_switch(monkeypatch, name, report)
    current = fake_current(monkeypatch)
    code, data = rota("selfcheck", *args)
    assert code == USAGE
    assert data == {
        "ok": False,
        "error": "refused",
        "message": "전환할 수 없습니다: link",
        "switch": report.to_json(),
    }
    assert current == []


@pytest.mark.usefixtures("selfcheckable")
def test_a_busy_switch_exits_20(rota: Call, monkeypatch: pytest.MonkeyPatch) -> None:
    report = SwitchReport("busy", None, None, None, None, ())
    fake_switch(monkeypatch, "apply_claude", report)
    code, data = rota("selfcheck", "--apply")
    assert code == 20
    assert data == {
        "ok": False,
        "error": "busy",
        "message": "다른 selfcheck가 실행 중입니다.",
        "switch": report.to_json(),
    }


@pytest.mark.usefixtures("selfcheckable")
def test_a_switch_error_exits_20(rota: Call, monkeypatch: pytest.MonkeyPatch) -> None:
    report = SwitchReport("error", "link_write", "2.1.319", None, None, ())
    fake_switch(monkeypatch, "rollback_claude", report)
    code, data = rota("selfcheck", "--rollback", "claude")
    assert code == 20
    assert data == {
        "ok": False,
        "error": "switch_error",
        "message": "전환 중 오류가 발생했습니다: link_write",
        "switch": report.to_json(),
    }


CODEX_APPLIED = SwitchReport("applied", None, "0.170.0", "0.160.0", None, ("0.150.0",))
CODEX_ROLLED_BACK = SwitchReport(
    "rolled_back", None, "0.160.0", "0.170.0", "codex@0.170.0", ()
)


def fake_codex_switch(
    monkeypatch: pytest.MonkeyPatch, name: str, report: SwitchReport
) -> Recorder:
    recorder = Recorder(report)
    monkeypatch.setattr(selfcheck_codex, name, recorder)
    return recorder


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_apply_codex_switches_codex(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    apply = fake_codex_switch(monkeypatch, "apply_codex", CODEX_APPLIED)
    rollback = fake_codex_switch(monkeypatch, "rollback_codex", CODEX_ROLLED_BACK)
    claude_apply = fake_switch(monkeypatch, "apply_claude", APPLIED)
    claude_rollback = fake_switch(monkeypatch, "rollback_claude", ROLLED_BACK)
    run = fake_run_claude(monkeypatch)
    codex = fake_run_codex(monkeypatch)
    code, data = rota("selfcheck", "--apply", "codex")
    assert code == 0, data
    assert data == {
        "ok": True,
        "switch": CODEX_APPLIED.to_json(),
        "current": CURRENTS_OK,
        "paused": [],
    }
    [call] = apply
    assert set(call) == {"args", "hub", "rota_home", "home", "now"}
    assert (call["args"], call["hub"], call["rota_home"], call["home"]) == (
        (),
        env.hub,
        env.rota_home,
        env.home,
    )
    assert rollback == [] and claude_apply == [] and claude_rollback == []
    assert run == [] and codex == []


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_rollback_codex_reports_the_hold_example(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    apply = fake_codex_switch(monkeypatch, "apply_codex", CODEX_APPLIED)
    rollback = fake_codex_switch(monkeypatch, "rollback_codex", CODEX_ROLLED_BACK)
    claude_rollback = fake_switch(monkeypatch, "rollback_claude", ROLLED_BACK)
    code, data = rota("selfcheck", "--rollback", "codex")
    assert code == 0, data
    assert data["switch"] == CODEX_ROLLED_BACK.to_json()
    assert data["current"] == CURRENTS_OK
    assert data["switch"]["hold"] == "codex@0.170.0"  # type: ignore[index]
    [call] = rollback
    assert set(call) == {"args", "rota_home", "home", "now"}
    assert (call["args"], call["rota_home"], call["home"]) == (
        (),
        env.rota_home,
        env.home,
    )
    assert apply == [] and claude_rollback == []


@pytest.mark.usefixtures("selfcheckable")
@pytest.mark.parametrize(
    ("args", "name"),
    [
        (("--apply", "codex"), "apply_codex"),
        (("--rollback", "codex"), "rollback_codex"),
    ],
)
def test_a_refused_codex_switch_exits_64_without_checking(
    rota: Call, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...], name: str
) -> None:
    report = SwitchReport("refused", "config", "0.160.0", None, None, ())
    fake_codex_switch(monkeypatch, name, report)
    current = fake_current(monkeypatch)
    code, data = rota("selfcheck", *args)
    assert code == USAGE
    assert data == {
        "ok": False,
        "error": "refused",
        "message": "전환할 수 없습니다: config",
        "switch": report.to_json(),
    }
    assert current == []


@pytest.mark.usefixtures("selfcheckable")
@pytest.mark.parametrize(
    ("status", "reason", "code", "error", "message"),
    [
        ("busy", None, 20, "busy", "다른 selfcheck가 실행 중입니다."),
        (
            "error",
            "config_write",
            20,
            "switch_error",
            "전환 중 오류가 발생했습니다: config_write",
        ),
    ],
)
def test_a_codex_switch_that_cannot_finish_exits_20(
    rota: Call,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    reason: str | None,
    code: int,
    error: str,
    message: str,
) -> None:
    report = SwitchReport(status, reason, "0.160.0", None, None, ())
    fake_codex_switch(monkeypatch, "apply_codex", report)
    assert rota("selfcheck", "--apply", "codex") == (
        code,
        {"ok": False, "error": error, "message": message, "switch": report.to_json()},
    )


@pytest.mark.usefixtures("selfcheckable")
def test_a_codex_switch_lifts_the_pause(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_run_claude(monkeypatch)
    fake_run_codex(monkeypatch)
    fake_send(monkeypatch)
    fake_current(monkeypatch)
    fake_codex_current(monkeypatch, CurrentCheck("mismatch", "path", "0.160.0"))
    rota("selfcheck")
    assert pause_rows(env) != []
    fake_codex_current(monkeypatch, CODEX_OK)
    fake_codex_switch(monkeypatch, "rollback_codex", CODEX_ROLLED_BACK)
    assert rota("selfcheck", "--rollback", "codex")[1]["paused"] == []
    assert pause_rows(env) == []


@pytest.mark.usefixtures("selfcheckable")
@pytest.mark.parametrize(
    "args",
    [
        ("--apply", "--rollback", "claude"),
        ("--rollback",),
        ("--apply", "other"),
        ("--rollback", "other"),
    ],
)
def test_bad_selfcheck_arguments_are_usage_errors(
    rota: Call, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    apply = fake_switch(monkeypatch, "apply_claude", APPLIED)
    run = fake_run_claude(monkeypatch)
    assert_error(rota("selfcheck", *args), USAGE, "usage")
    assert apply == [] and run == []


# Codex in rota open, rota selfcheck (m-selfcheck-codex-cli)

CODEX_NO_RECORD_WARNING = (
    "Codex 지금 버전 기록이 없어 새 배분을 멈췄습니다. "
    "selfcheck가 초기 기록을 만들면 풀립니다."
)
CODEX_PATH_WARNINGS = [
    "Codex가 마지막 전환 기록과 다릅니다(path). 새 배분을 멈췄습니다.",
    "~/.rota/config의 [agents] codex가 ~/.rota/bin/codex를 가리키는지 확인하세요.",
]


@pytest.mark.usefixtures("openable")
def test_open_checks_the_configured_codex_path(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_current = fake_codex_current(monkeypatch)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert codex_current == [
        {"args": (), "rota_home": env.rota_home, "codex_path": Path(CODEX_BIN)}
    ]
    assert data["warnings"] == []
    assert pause_rows(env) == []


@pytest.mark.usefixtures("openable")
def test_open_pauses_and_notifies_for_codex_alone(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_codex_current(monkeypatch, CurrentCheck("no_record", None, None))
    sent = fake_send(monkeypatch)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["warnings"] == [CODEX_NO_RECORD_WARNING]
    assert pause_rows(env) == [("agent_unverified", "codex=no_record")]
    assert [(c["args"], c["target"]) for c in sent] == [
        (("agent_unverified",), "codex")
    ]


@pytest.mark.usefixtures("openable")
def test_open_names_both_agents_in_order(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_current(monkeypatch, CurrentCheck("no_record", None, None))
    fake_codex_current(monkeypatch, CurrentCheck("mismatch", "path", "0.160.0"))
    sent = fake_send(monkeypatch)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert data["warnings"] == [NO_RECORD_WARNING, *CODEX_PATH_WARNINGS]
    assert pause_rows(env) == [
        ("agent_unverified", "claude=no_record,codex=mismatch:path")
    ]
    assert [(c["args"], c["target"]) for c in sent] == [
        (("agent_unverified",), "claude,codex")
    ]


@pytest.mark.usefixtures("openable")
def test_open_without_a_codex_path_does_not_check_codex(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    write(env.rota_home / "config", f'[agents]\nclaude = "{CLAUDE_BIN}"\n')
    codex_current = fake_codex_current(monkeypatch)
    fake_send(monkeypatch)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert codex_current == []
    assert pause_rows(env) == [("agent_unverified", "codex=error:not_configured")]


@pytest.mark.usefixtures("openable")
def test_open_lifts_the_pause_only_when_both_agents_are_verified(
    rota: Call, env: Env, terminals: list[FakeTerminal], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_send(monkeypatch)
    fake_codex_current(monkeypatch, CurrentCheck("mismatch", "path", "0.160.0"))
    rota("open", TARGET)
    open_options(terminals)["exists"] = True
    fake_current(monkeypatch, CurrentCheck("ok", None, "2.1.326"))
    rota("open", TARGET)
    assert pause_rows(env) == [("agent_unverified", "codex=mismatch:path")]
    fake_codex_current(monkeypatch)
    rota("open", TARGET)
    assert pause_rows(env) == []


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_runs_codex_after_claude_with_the_same_time(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    def claude(**kwargs: object) -> ClaudeReport:
        order.append("claude")
        claude_calls.append(kwargs)
        return CLAUDE_REPORT

    def codex(**kwargs: object) -> CodexReport:
        order.append("codex")
        codex_calls.append(kwargs)
        return CODEX_REPORT

    claude_calls: list[dict[str, object]] = []
    codex_calls: list[dict[str, object]] = []
    monkeypatch.setattr(selfcheck, "run_claude", claude)
    monkeypatch.setattr(selfcheck_codex, "run_codex", codex)
    code, data = rota("selfcheck")
    assert code == 0, data
    assert order == ["claude", "codex"]
    [call] = codex_calls
    assert set(call) == {"hub", "rota_home", "home", "settings", "now"}
    assert (call["hub"], call["rota_home"], call["home"]) == (
        env.hub,
        env.rota_home,
        env.home,
    )
    assert call["settings"].codex_path == Path(CODEX_BIN)  # type: ignore[attr-defined]
    assert call["now"] == claude_calls[0]["now"]
    assert data["codex"] == CODEX_REPORT.to_json()


@pytest.mark.usefixtures("selfcheckable")
def test_a_codex_selfcheck_error_exits_20(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_run_claude(monkeypatch)
    report = CodexReport("error", "io", None, None, None, (), (), False, None)
    fake_run_codex(monkeypatch, report)
    code, data = rota("selfcheck")
    assert code == 20
    assert data["ok"] is False
    assert data["error"] == "selfcheck_error"
    assert data["message"] == "selfcheck를 완료하지 못했습니다."
    assert data["claude"] == CLAUDE_REPORT.to_json()
    assert data["codex"] == report.to_json()
    assert data["current"] == CURRENTS_OK


@pytest.mark.usefixtures("selfcheckable")
@pytest.mark.parametrize(
    "status", ["busy", "unverified", "unknown", "up_to_date", "not_automated"]
)
def test_other_codex_statuses_exit_zero(
    rota: Call, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    fake_run_claude(monkeypatch)
    report = CodexReport(status, None, None, None, None, (), (), False, None)
    fake_run_codex(monkeypatch, report)
    code, data = rota("selfcheck")
    assert code == 0, data
    assert data["ok"] is True
    assert data["codex"]["status"] == status  # type: ignore[index]


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_pauses_for_codex_and_lifts_after_the_bootstrap(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_run_claude(monkeypatch)
    sent = fake_send(monkeypatch)
    fake_codex_current(monkeypatch, CurrentCheck("no_record", None, None))
    code, data = rota("selfcheck")
    assert code == 0, data
    assert data["paused"] == ["agent_unverified"]
    assert data["current"] == {
        "claude": CURRENT_OK.to_json(),
        "codex": {"status": "no_record", "reason": None, "version": None},
    }
    assert pause_rows(env) == [("agent_unverified", "codex=no_record")]
    fake_codex_current(monkeypatch)
    assert rota("selfcheck")[1]["paused"] == []
    assert [(c["args"], c["target"]) for c in sent] == [
        (("agent_unverified",), "codex")
    ]


# rota show (schemas/cli/show.v1.json)


def show_schema_errors(data: dict[str, object]) -> list[str]:
    import jsonschema

    schema = json.loads(
        (HUB_SOURCE / "schemas" / "cli" / "show.v1.json").read_text(encoding="utf-8")
    )
    validator = jsonschema.Draft202012Validator(schema)
    return [error.message for error in validator.iter_errors(data)]


def test_show_prints_the_task_record_with_schema_version(rota: Call, env: Env) -> None:
    insert(env, pr_url=URL)
    paths = env.paths
    write(paths.results / f"{TASK}.json", json.dumps({"task_id": TASK}))
    write(paths.reviews / f"{TASK}.json", review_text())
    write(paths.triage_path(TASK), "# triage\n")
    code, data = rota("show", TASK)
    assert code == 0, data
    assert list(data) == [
        "ok",
        "schema_version",
        "task",
        "spec",
        "result",
        "gates",
        "review",
        "triage",
        "runs",
    ]
    assert data["ok"] is True
    assert data["schema_version"] == 1
    task = data["task"]
    assert isinstance(task, dict)
    assert task["id"] == TASK
    assert task["state"] == "pr_open"
    assert task["pr_url"] == URL
    assert data["result"] == {"task_id": TASK}
    assert data["review"] == json.loads(review_text())
    assert data["triage"] == str(paths.triage_path(TASK))
    assert show_schema_errors(data) == []


def test_show_of_a_prepared_task_matches_the_schema(
    rota: Call, env: Env, target: None
) -> None:
    worktree = prepare(rota, env)
    code, data = rota("show", TASK)
    assert code == 0, data
    assert show_schema_errors(data) == []
    task = data["task"]
    assert isinstance(task, dict)
    assert task["worktree"] == str(worktree)
    assert task["state"] == "prepared"
    spec = data["spec"]
    assert isinstance(spec, dict)
    assert spec["id"] == TASK
    assert spec["title"] == TITLE
    assert data["runs"] == []
    assert data["gates"] == []


def test_show_of_a_run_task_lists_the_run_and_its_log(
    rota: Call, env: Env, target: None
) -> None:
    worktree = judge(rota, env)
    code, data = rota("show", TASK)
    assert code == 0, data
    assert show_schema_errors(data) == []
    runs = data["runs"]
    assert isinstance(runs, list) and len(runs) == 1
    assert runs[0]["worktree"] == str(worktree)
    assert runs[0]["outcome"] == "DONE"
    assert runs[0]["log_path"] == str(env.paths.logs / f"{TASK}.1.log")
    assert isinstance(data["result"], dict)


def test_show_of_a_gated_task_lists_its_gates(
    rota: Call, env: Env, target: None
) -> None:
    make_ready(rota, env)
    code, data = rota("show", TASK)
    assert code == 0, data
    assert show_schema_errors(data) == []
    gates = data["gates"]
    assert isinstance(gates, list)
    assert [(g["attempt"], g["gate"], g["passed"]) for g in gates] == [
        (1, "G1", True),
        (1, "G2", True),
        (1, "G3", True),
    ]
    assert data["task"]["state"] == "ready"


def test_show_of_an_unknown_task_is_refused_with_schema_version(rota: Call) -> None:
    result = rota("show", "nope")
    assert_error(result, USAGE, "refused")
    data = result[1]
    assert list(data)[:2] == ["ok", "schema_version"]
    assert data["schema_version"] == 1
    assert show_schema_errors(data) == []


def test_show_of_another_targets_task_is_refused(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env)
    monkeypatch.setenv("ROTA_TARGET", "other")
    result = rota("show", TASK)
    assert_error(result, USAGE, "refused")
    assert result[1]["schema_version"] == 1
    assert show_schema_errors(result[1]) == []


def test_show_works_in_the_task_target_session(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env)
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("show", TASK)
    assert code == 0, data


def test_show_needs_neither_the_hub_nor_a_registered_target(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env)
    monkeypatch.delenv("ROTA_HUB")
    code, data = rota("show", TASK)
    assert code == 0, data
    assert data["spec"] is None


def test_show_changes_no_task_state(rota: Call, env: Env) -> None:
    insert(env, state=TaskState.JUDGING)
    code, _ = rota("show", TASK)
    assert code == 0
    conn = connect(env)
    try:
        task = store.get_task(conn, TASK)
        assert task is not None
        assert task.state is TaskState.JUDGING
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        conn.close()


def test_other_commands_still_omit_schema_version_in_errors(rota: Call) -> None:
    result = rota("close", "nope", unchecked=True)
    assert_error(result, USAGE, "refused")
    assert "schema_version" not in result[1]


# rota events (schemas/cli/events.v2.json)


def events_schema_errors(data: dict[str, object]) -> list[str]:
    import jsonschema

    schema = json.loads(
        (HUB_SOURCE / "schemas" / "cli" / "events.v2.json").read_text(encoding="utf-8")
    )
    validator = jsonschema.Draft202012Validator(schema)
    return [error.message for error in validator.iter_errors(data)]


EVENT_KEYS = [
    "schema_version",
    "id",
    "kind",
    "task_id",
    "target",
    "session_id",
    "from_state",
    "to_state",
    "actor",
    "note",
    "at",
]


def run_events(
    capsys: pytest.CaptureFixture[str], *args: str
) -> tuple[int, list[dict]]:
    code = main(["events", *args])
    captured = capsys.readouterr()
    sys.stderr.write(captured.err)
    out = captured.out
    assert out == "" or out.endswith("\n"), out
    return code, [json.loads(line) for line in out.splitlines()]


def add_events(env: Env) -> None:
    """Record three events: feat-x, other-y (target other), feat-x."""
    insert(env, state=TaskState.PREPARED)
    insert(env, "other-y", TaskState.PREPARED, target="other")
    conn = connect(env)
    try:
        store.transition(
            conn,
            TASK,
            TaskState.PREPARED,
            TaskState.RESERVED,
            actor="rota",
            note="메모",
        )
        store.transition(
            conn, "other-y", TaskState.PREPARED, TaskState.QUEUED, actor="rota"
        )
        store.transition(
            conn, TASK, TaskState.RESERVED, TaskState.RUNNING, actor="rota"
        )
    finally:
        conn.close()


def test_events_prints_every_event_as_json_lines(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    add_events(env)
    code, lines = run_events(capsys)
    assert code == 0
    assert [(e["id"], e["task_id"], e["target"]) for e in lines] == [
        (1, TASK, TARGET),
        (2, "other-y", "other"),
        (3, TASK, TARGET),
    ]
    for line in lines:
        assert list(line) == EVENT_KEYS
        assert events_schema_errors(line) == []
    assert lines[0]["note"] == "메모"
    assert lines[1]["note"] is None
    assert (lines[0]["from_state"], lines[0]["to_state"]) == ("prepared", "reserved")


def test_events_prints_wait_lines_in_the_same_stream(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_events(env)
    conn = connect(env)
    try:
        store.record_wait(
            conn,
            kind="wait_start",
            target=TARGET,
            session_id="session-1",
            note="permission_request",
            at="2026-11-24T12:00:00+00:00",
        )
        store.record_wait(
            conn,
            kind="wait_start",
            target="other",
            session_id="session-2",
            note="idle_prompt",
            at="2026-11-24T12:00:01+00:00",
        )
    finally:
        conn.close()
    code, lines = run_events(capsys, "--since", "3")
    assert code == 0
    assert [(e["id"], e["kind"], e["target"]) for e in lines] == [
        (4, "wait_start", TARGET),
        (5, "wait_start", "other"),
    ]
    for line in lines:
        assert list(line) == EVENT_KEYS
        assert events_schema_errors(line) == []
    assert lines[0]["task_id"] is None
    assert lines[0]["session_id"] == "session-1"
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, lines = run_events(capsys)
    assert [(e["id"], e["kind"]) for e in lines] == [
        (1, "transition"),
        (3, "transition"),
        (4, "wait_start"),
    ]


def test_an_events_internal_error_carries_version_2(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(events, "stream", broken)
    code, lines = run_events(capsys)
    assert code == 70
    assert len(lines) == 1
    assert lines[0]["ok"] is False
    assert lines[0]["error"] == "internal"
    assert lines[0]["schema_version"] == 2
    assert events_schema_errors(lines[0]) == []


def test_other_contract_errors_keep_version_1(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    code, data = rota_show_missing(capsys)
    assert code != 0
    assert data["ok"] is False
    assert data["schema_version"] == 1


def rota_show_missing(
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, object]]:
    code = main(["show", "no-such-task"])
    captured = capsys.readouterr()
    sys.stderr.write(captured.err)
    return code, json.loads(captured.out)


def test_events_prints_no_final_object(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    add_events(env)
    code, lines = run_events(capsys)
    assert code == 0
    assert all("ok" not in line for line in lines)


def test_events_with_no_events_prints_nothing(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["events"])
    assert code == 0
    assert capsys.readouterr().out == ""


def test_events_since_skips_earlier_events(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    add_events(env)
    code, lines = run_events(capsys, "--since", "2")
    assert code == 0
    assert [e["id"] for e in lines] == [3]
    code, lines = run_events(capsys, "--since", "0")
    assert [e["id"] for e in lines] == [1, 2, 3]


def test_events_target_keeps_only_that_target(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    add_events(env)
    code, lines = run_events(capsys, "--target", "other")
    assert code == 0
    assert [e["id"] for e in lines] == [2]


def test_events_in_a_session_shows_only_the_session_target(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_events(env)
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, lines = run_events(capsys)
    assert code == 0
    assert [e["id"] for e in lines] == [1, 3]
    code, lines = run_events(capsys, "--target", TARGET)
    assert code == 0
    assert [e["id"] for e in lines] == [1, 3]


def test_events_target_other_than_the_session_is_refused(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_events(env)
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, lines = run_events(capsys, "--target", "other")
    assert code == USAGE
    assert len(lines) == 1
    assert_error((code, lines[0]), USAGE, "refused")
    assert list(lines[0])[:2] == ["ok", "schema_version"]
    assert lines[0]["schema_version"] == 2
    assert events_schema_errors(lines[0]) == []


def test_events_unregistered_target_is_not_an_error(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    add_events(env)
    code, lines = run_events(capsys, "--target", "nobody")
    assert code == 0
    assert lines == []


@pytest.mark.parametrize(
    "args",
    [
        ("--target", "bad/name"),
        ("--target", ""),
        ("--since", "-1"),
        ("--since", "x"),
        ("--since", "1.5"),
        ("--bogus",),
        ("extra",),
    ],
)
def test_events_bad_arguments_are_usage_errors_with_schema_version(
    env: Env, capsys: pytest.CaptureFixture[str], args: tuple[str, ...]
) -> None:
    add_events(env)
    code, lines = run_events(capsys, *args)
    assert len(lines) == 1
    assert_error((code, lines[0]), USAGE, "usage")
    assert list(lines[0])[:2] == ["ok", "schema_version"]
    assert lines[0]["schema_version"] == 2
    assert events_schema_errors(lines[0]) == []


def test_events_needs_no_hub(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_events(env)
    monkeypatch.delenv("ROTA_HUB")
    code, lines = run_events(capsys)
    assert code == 0
    assert [e["id"] for e in lines] == [1, 2, 3]


def test_events_changes_no_state(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    add_events(env)
    code, _ = run_events(capsys)
    assert code == 0
    conn = connect(env)
    try:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2
        assert state_of(env) is TaskState.RUNNING
    finally:
        conn.close()


def test_events_restores_the_sigterm_handler(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    import signal
    import threading

    add_events(env)
    called: list[int] = []

    def early(signum: int, frame: object) -> None:
        called.append(signum)
        raise RuntimeError("SIGTERM arrived before rota events handled it")

    previous = signal.signal(signal.SIGTERM, early)
    try:
        timer = threading.Timer(1.5, os.kill, (os.getpid(), signal.SIGTERM))
        timer.start()
        try:
            code, lines = run_events(capsys, "--follow")
        finally:
            timer.cancel()
        assert code == 0
        assert [e["id"] for e in lines] == [1, 2, 3]
        assert called == []
        assert signal.getsignal(signal.SIGTERM) is early
        code, _ = run_events(capsys)
        assert code == 0
        assert signal.getsignal(signal.SIGTERM) is early
    finally:
        signal.signal(signal.SIGTERM, previous)


# rota events in a real process: --follow, signals and a closed pipe

EVENTS_PROCESS = (
    "import signal; signal.signal(signal.SIGINT, signal.default_int_handler); "
    "from rota.cli import main; raise SystemExit(main())"
)


def start_events(*args: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", EVENTS_PROCESS, "events", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=os.environ,
    )


def read_lines(
    process: subprocess.Popen[bytes],
    count: int,
    timeout: float = 15.0,
    *,
    exact: bool = True,
) -> list[dict]:
    """Read count JSON lines from the process's stdout within timeout seconds.

    exact also fails when more than count lines arrived; otherwise the first count
    lines are returned and the rest is dropped.
    """
    import select
    import time

    assert process.stdout is not None
    buffer = b""
    deadline = time.monotonic() + timeout
    while buffer.count(b"\n") < count:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        ready, _, _ = select.select([process.stdout], [], [], left)
        if not ready:
            break
        chunk = os.read(process.stdout.fileno(), 65536)
        if not chunk:
            break
        buffer += chunk
    complete = buffer.count(b"\n")
    assert complete == count if exact else complete >= count, (buffer, process.poll())
    lines = buffer.split(b"\n")[:count]
    return [json.loads(line.decode("utf-8")) for line in lines]


def finish(process: subprocess.Popen[bytes]) -> tuple[int, bytes, bytes]:
    try:
        out, err = process.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise
    return process.returncode, out, err


@pytest.mark.parametrize("signame", ["SIGTERM", "SIGINT"])
def test_follow_prints_new_events_and_ends_on_a_signal(env: Env, signame: str) -> None:
    import signal

    add_events(env)
    process = start_events("--follow", "--target", TARGET)
    try:
        assert [e["id"] for e in read_lines(process, 2)] == [1, 3]
        conn = connect(env)
        try:
            store.transition(
                conn, TASK, TaskState.RUNNING, TaskState.JUDGING, actor="rota"
            )
        finally:
            conn.close()
        new = read_lines(process, 1)
        assert [(e["id"], e["to_state"]) for e in new] == [(4, "judging")]
        assert events_schema_errors(new[0]) == []
        process.send_signal(getattr(signal, signame))
        code, out, err = finish(process)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert code == 0, err
    assert out == b""
    assert err == b""


def test_a_closed_pipe_ends_events_quietly(env: Env) -> None:
    insert(env, state=TaskState.PREPARED)
    conn = connect(env)
    try:
        conn.executemany(
            "INSERT INTO events (task_id, from_state, to_state, actor, note, at)"
            " VALUES (?, 'prepared', 'queued', 'rota', ?, 'x')",
            [(TASK, "n" * 200) for _ in range(3000)],
        )
    finally:
        conn.close()
    process = start_events()
    try:
        assert [e["id"] for e in read_lines(process, 1, exact=False)] == [1]
        assert process.stdout is not None
        process.stdout.close()
        process.stdout = None
        code, _, err = finish(process)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert code == 0, err
    assert err == b""


# Output contract for status and doctor (schemas/cli/<command>.v1.json)


def contract_errors(command: str, data: dict[str, object]) -> list[str]:
    import jsonschema

    schema = json.loads(
        (HUB_SOURCE / "schemas" / "cli" / f"{command}.v1.json").read_text(
            encoding="utf-8"
        )
    )
    validator = jsonschema.Draft202012Validator(schema)
    return [error.message for error in validator.iter_errors(data)]


def assert_versioned(data: dict[str, object]) -> None:
    assert list(data)[:2] == ["ok", "schema_version"], data
    assert data["schema_version"] == 1


def test_status_of_a_new_home_matches_the_contract(rota: Call) -> None:
    code, data = rota("status")
    assert code == 0, data
    assert_versioned(data)
    assert contract_errors("status", data) == []


def test_status_with_tasks_chains_and_pauses_matches_the_contract(
    rota: Call, env: Env
) -> None:
    insert(env, "with-pr", pr_url=URL)
    add_blocked_chain(env, TARGET, "mine")
    add_pauses(env, "disk")
    assert rota("next")[0] == 0
    code, data = rota("status")
    assert code == 0, data
    assert_versioned(data)
    assert len(data["tasks"]) == 3  # type: ignore[arg-type]
    assert data["blocked_chains"] != []
    assert data["paused"] != []
    assert contract_errors("status", data) == []


def test_status_usage_error_matches_the_contract(rota: Call) -> None:
    result = rota("status", "--bogus")
    assert_error(result, USAGE, "usage")
    assert_versioned(result[1])
    assert contract_errors("status", result[1]) == []


def test_status_without_an_absolute_rota_home_is_a_versioned_usage_error(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROTA_HOME", "relative")
    result = rota("status")
    assert_error(result, USAGE, "usage")
    assert_versioned(result[1])
    assert contract_errors("status", result[1]) == []


@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyboardInterrupt()])
def test_status_internal_errors_match_the_contract(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    def broken(*args: object, **kwargs: object) -> object:
        raise error

    monkeypatch.setattr(store, "list_tasks", broken)
    result = rota("status")
    assert_error(result, INTERNAL, "internal")
    assert_versioned(result[1])
    assert contract_errors("status", result[1]) == []


def test_status_human_output_is_unchanged(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    insert(env)
    assert main(["status", "--human"]) == 0
    out = capsys.readouterr().out
    assert "schema_version" not in out
    assert out.startswith(f"{TASK} pr_open ")


@pytest.mark.usefixtures("target")
def test_doctor_success_matches_the_contract(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = DoctorCheck(
        target=TARGET, item="disk", level=CheckLevel.WARN, detail="low", at="t"
    )
    fake_doctor(monkeypatch, DoctorReport(checks=(check,), paused=("disk",)))
    code, data = rota("doctor")
    assert code == 0, data
    assert_versioned(data)
    assert contract_errors("doctor", data) == []
    assert data["checks"] == [
        {"target": TARGET, "item": "disk", "level": "warn", "at": "t", "detail": "low"}
    ]


@pytest.mark.usefixtures("target")
def test_doctor_with_gc_matches_the_contract(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    gc_report = GcReport(dry_run=False, removed_files=("a",))
    fake_doctor(monkeypatch, DoctorReport(gc=gc_report))
    code, data = rota("doctor")
    assert code == 0, data
    assert_versioned(data)
    assert contract_errors("doctor", data) == []


def test_doctor_internal_error_keeps_the_report_and_matches_the_contract(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = DoctorCheck(
        target="", item="network", level=CheckLevel.OK, detail=None, at="t"
    )
    fake_doctor(monkeypatch, DoctorReport(checks=(check,), errors=("disk OSError",)))
    result = rota("doctor")
    assert_error(result, INTERNAL, "internal")
    data = result[1]
    assert_versioned(data)
    assert data["errors"] == ["disk OSError"]
    assert contract_errors("doctor", data) == []


def test_doctor_without_the_hub_is_a_versioned_usage_error(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROTA_HUB")
    result = rota("doctor")
    assert_error(result, USAGE, "usage")
    assert_versioned(result[1])
    assert contract_errors("doctor", result[1]) == []


def test_doctor_refusal_matches_the_contract(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(env.rota_home / "config", "[doctor]\ndisk_warn_gb = 1\ndisk_fail_gb = 5\n")
    fake_doctor(monkeypatch)
    result = rota("doctor")
    assert_error(result, USAGE, "refused")
    assert_versioned(result[1])
    assert contract_errors("doctor", result[1]) == []


@pytest.mark.usefixtures("target")
def test_doctor_unexpected_errors_match_the_contract(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(conn: sqlite3.Connection, **kwargs: object) -> DoctorReport:
        raise KeyboardInterrupt

    monkeypatch.setattr(doctor, "run_doctor", broken)
    result = rota("doctor")
    assert_error(result, INTERNAL, "internal")
    assert_versioned(result[1])
    assert contract_errors("doctor", result[1]) == []


@pytest.mark.parametrize(
    "args",
    [("next",), ("gc", "--bogus"), ("selfcheck", "--bogus"), ("track", "status", "-x")],
)
def test_commands_outside_the_contract_stay_unversioned(
    rota: Call, args: tuple[str, ...]
) -> None:
    _, data = rota(*args)
    assert "schema_version" not in data


# rota explore (technical design 4.16, ADR 0029)


EXPLORE_ID = "q1"


def explore_question(env: Env, eid: str = EXPLORE_ID) -> Path:
    path = env.paths.root / "explore" / f"{eid}.md"
    write(path, "app.py에는 무엇이 있나?\n")
    return path


def explore_answer(env: Env, monkeypatch: pytest.MonkeyPatch, value: object) -> None:
    path = env.drafts / "answer.json"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    write(path, text)
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "explore_answer")
    monkeypatch.setenv("ROTA_FAKE_ANSWER_FILE", str(path))


def valid_explore_answer(eid: str = EXPLORE_ID) -> dict[str, object]:
    return {
        "explore_id": eid,
        "claims": [
            {
                "statement": "app.py의 첫 줄은 base다.",
                "path": "src/app.py",
                "line": 1,
                "method": "read",
            }
        ],
        "unresolved": [],
    }


def explore_files(env: Env, n: int = 1) -> dict[str, str]:
    return {
        "answer_path": str(env.paths.root / "explore" / f"{EXPLORE_ID}.json"),
        "log_path": str(env.paths.logs / "explore" / f"{EXPLORE_ID}.{n}.log"),
    }


@pytest.mark.usefixtures("target")
def test_explore_saves_a_checked_answer(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    question = explore_question(env)
    explore_answer(env, monkeypatch, valid_explore_answer())
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("explore", str(question))
    assert code == 0, data
    assert data == {
        "ok": True,
        "explore_id": EXPLORE_ID,
        "form": "answer",
        "outcome": "saved",
        "exit_code": 0,
        **explore_files(env),
        "claims": 1,
        "unresolved": 0,
        "proxy_denials": 0,
    }
    saved = json.loads(Path(data["answer_path"]).read_text(encoding="utf-8"))
    assert saved == valid_explore_answer()


@pytest.mark.usefixtures("target")
def test_explore_changes_no_task_state(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def status() -> tuple[int, dict[str, object]]:
        # elapsed_sec follows the wall clock and can move by a second between
        # the two calls on a slow machine; the task state is what must not move.
        code, data = rota("status")
        for task in data["tasks"]:
            task.pop("elapsed_sec")
        return code, data

    insert(env, state=TaskState.PREPARED)
    before = status()
    explore_question(env)
    explore_answer(env, monkeypatch, valid_explore_answer())
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("explore", str(explore_question(env)))
    assert code == 0, data
    assert status() == before


@pytest.mark.usefixtures("target")
def test_explore_reads_a_worktree_given_with_dir(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = env.paths.worktrees / "feat-x"
    write(worktree / "only.py", "x = 1\n")
    value = valid_explore_answer()
    value["claims"][0]["path"] = "only.py"
    explore_answer(env, monkeypatch, value)
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("explore", str(explore_question(env)), "--dir", str(worktree))
    assert code == 0, data
    assert data["outcome"] == "saved"


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize(
    ("scenario", "outcome", "code"),
    [
        ("review_no_output", "failed", 20),
        ("review_fail", "failed", 20),
        ("review_usage_limit", "quota", 40),
    ],
)
def test_explore_reports_runs_that_saved_nothing(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    outcome: str,
    code: int,
) -> None:
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", scenario)
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    result = rota("explore", str(explore_question(env)))
    assert result[0] == code, result
    data = result[1]
    assert (data["ok"], data["outcome"]) == (False, outcome)
    assert (data["claims"], data["unresolved"]) == (0, 0)
    assert not Path(data["answer_path"]).exists()


@pytest.mark.usefixtures("target")
def test_explore_reports_an_invalid_answer(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    explore_answer(env, monkeypatch, valid_explore_answer("q2"))
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("explore", str(explore_question(env)))
    assert code == 20, data
    assert data == {
        "ok": False,
        "explore_id": EXPLORE_ID,
        "form": "answer",
        "outcome": "invalid",
        "exit_code": 0,
        **explore_files(env),
        "claims": 0,
        "unresolved": 0,
        "proxy_denials": 0,
    }


def valid_task_draft(eid: str = EXPLORE_ID) -> dict[str, object]:
    return {
        "explore_id": eid,
        "form": "task",
        "draft": {
            "purpose": "app.py를 고친다.",
            "grade": {"value": "L2", "reason": "한 모듈만 바꾼다."},
            "modify": ["src/app.py"],
            "read": ["src/**"],
            "interfaces": [],
            "done": ["테스트가 통과한다."],
            "verify": ".venv/bin/python -m pytest",
            "depends_on": [],
        },
        "claims": valid_explore_answer(eid)["claims"],
        "unresolved": [],
    }


@pytest.mark.usefixtures("target")
def test_explore_saves_a_task_draft_with_form_task(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    explore_answer(env, monkeypatch, valid_task_draft())
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("explore", str(explore_question(env)), "--form", "task")
    assert code == 0, data
    assert data == {
        "ok": True,
        "explore_id": EXPLORE_ID,
        "form": "task",
        "outcome": "saved",
        "exit_code": 0,
        **explore_files(env),
        "claims": 1,
        "unresolved": 0,
        "proxy_denials": 0,
    }
    saved = json.loads(Path(data["answer_path"]).read_text(encoding="utf-8"))
    assert saved == valid_task_draft()


@pytest.mark.usefixtures("target")
def test_explore_with_form_investigate_refuses_a_task_draft(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    explore_answer(env, monkeypatch, valid_task_draft())
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("explore", str(explore_question(env)), "--form", "investigate")
    assert code == 20, data
    assert (data["ok"], data["form"], data["outcome"]) == (
        False,
        "investigate",
        "invalid",
    )
    assert not Path(data["answer_path"]).exists()


@pytest.mark.usefixtures("target")
def test_explore_without_form_refuses_a_task_draft(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    explore_answer(env, monkeypatch, valid_task_draft())
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("explore", str(explore_question(env)))
    assert code == 20, data
    assert (data["form"], data["outcome"]) == ("answer", "invalid")


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize("form", ["draft", "TASK", ""])
def test_explore_refuses_an_unknown_form(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    explore_answer(env, monkeypatch, valid_task_draft())
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    result = rota("explore", str(explore_question(env)), "--form", form)
    assert_error(result, USAGE, "usage")
    assert not (env.paths.logs / "explore").exists()


@pytest.mark.usefixtures("target")
def test_explore_is_busy_at_the_a_lane_limit(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = env.paths.root / "explore"
    root.mkdir(parents=True, exist_ok=True)
    handles = []
    try:
        for name in ("a", "b"):
            handle = (root / f"{name}.lock").open("a+")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handles.append(handle)
        explore_answer(env, monkeypatch, valid_explore_answer())
        monkeypatch.setenv("ROTA_TARGET", TARGET)
        code, data = rota("explore", str(explore_question(env)))
    finally:
        for handle in handles:
            handle.close()
    assert code == 30, data
    assert data == {
        "ok": False,
        "explore_id": EXPLORE_ID,
        "form": "answer",
        "outcome": "busy",
        "exit_code": None,
        "answer_path": explore_files(env)["answer_path"],
        "log_path": None,
        "claims": 0,
        "unresolved": 0,
        "proxy_denials": 0,
    }
    assert not (env.paths.logs / "explore").exists()


@pytest.mark.usefixtures("target")
def test_explore_refuses_a_bad_question_or_dir(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    bad = env.paths.root / "explore" / "Bad.md"
    write(bad, "질문\n")
    assert_error(rota("explore", str(bad)), USAGE, "refused")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    assert_error(
        rota("explore", str(explore_question(env)), "--dir", str(outside)),
        USAGE,
        "refused",
    )
    assert not (env.paths.logs / "explore").exists()


def test_explore_needs_rota_target(rota: Call, env: Env) -> None:
    assert_error(rota("explore", str(explore_question(env))), USAGE, "usage")


@pytest.mark.usefixtures("target")
def test_explore_refuses_an_unregistered_target(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROTA_TARGET", "unknown")
    assert_error(rota("explore", str(explore_question(env))), USAGE, "refused")


@pytest.mark.parametrize(
    "args",
    [("explore",), ("explore", "a.md", "b.md"), ("explore", "a.md", "--dir")],
)
def test_explore_bad_arguments_are_a_usage_error(
    rota: Call, args: tuple[str, ...]
) -> None:
    assert_error(rota(*args), USAGE, "usage")


# rota roadmap (m-p5-roadmap, schemas/cli/roadmap.v1.json)

ROADMAP = """schema_version = 1

[[phase]]
id = "P5a"
title = "파이프라인 확장"
status = "current"
exit = ["1주 무인 운용"]

  [[phase.milestone]]
  id = "M19"
  title = "파이프라인 확장"
"""


def push_roadmap(repo: Path, text: str = ROADMAP) -> str:
    write(repo / "docs" / "roadmap.toml", text)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "roadmap")
    git(repo, "push", "-q", "origin", "main")
    return git(repo, "rev-parse", "HEAD")


def insert_milestone_task(
    env: Env, task_id: str, state: TaskState, milestone: str | None
) -> None:
    insert(env, task_id, state)
    conn = connect(env)
    try:
        conn.execute(
            "UPDATE tasks SET milestone = ? WHERE id = ?", (milestone, task_id)
        )
    finally:
        conn.close()


@pytest.mark.usefixtures("target")
def test_roadmap_reports_the_session_targets_progress(
    rota: Call, env: Env, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = push_roadmap(repo)
    insert_milestone_task(env, "done-1", TaskState.CLOSED, "M19")
    insert_milestone_task(env, "open-1", TaskState.PR_OPEN, "M19")
    insert_milestone_task(env, "elsewhere", TaskState.CLOSED, "M77")
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("roadmap")
    assert code == 0, data
    assert contract_errors("roadmap", data) == []
    assert list(data)[:2] == ["ok", "schema_version"]
    assert (data["target"], data["ref"], data["commit"]) == (
        TARGET,
        "origin/main",
        commit,
    )
    [phase] = data["phases"]  # type: ignore[misc]
    [m19] = phase["milestones"]
    assert (m19["total"], m19["done"], m19["progress"]) == (2, 1, 0.5)
    assert data["unknown_milestones"] == [
        {"milestone": "M77", "chains": [{"tasks": ["elsewhere"], "state": "closed"}]}
    ]
    assert data["no_milestone"] == 0


@pytest.mark.usefixtures("target")
def test_roadmap_takes_the_target_option_outside_a_session(
    rota: Call, repo: Path
) -> None:
    push_roadmap(repo)
    code, data = rota("roadmap", "--target", TARGET)
    assert code == 0, data
    assert data["target"] == TARGET
    assert contract_errors("roadmap", data) == []


def test_roadmap_without_a_target_is_no_target(rota: Call) -> None:
    code, data = rota("roadmap")
    assert code == USAGE
    assert data["error"] == "no_target"
    assert data["schema_version"] == 1
    assert contract_errors("roadmap", data) == []


def test_roadmap_for_an_unregistered_target_is_unknown_target(rota: Call) -> None:
    code, data = rota("roadmap", "--target", "nobody")
    assert code == USAGE
    assert data["error"] == "unknown_target"
    assert contract_errors("roadmap", data) == []


def test_roadmap_for_another_target_than_the_session_is_refused(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    assert_error(rota("roadmap", "--target", "other"), USAGE, "refused")


@pytest.mark.parametrize("name", ["bad/name", ""])
def test_roadmap_with_a_bad_target_name_is_a_usage_error(rota: Call, name: str) -> None:
    code, data = rota("roadmap", "--target", name)
    assert_error((code, data), USAGE, "usage")
    assert data["schema_version"] == 1


def test_roadmap_needs_the_hub(rota: Call, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ROTA_HUB")
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    assert_error(rota("roadmap"), USAGE, "usage")


@pytest.mark.usefixtures("target")
def test_roadmap_without_the_file_is_no_roadmap(
    rota: Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("roadmap")
    assert code == USAGE
    assert data["error"] == "no_roadmap"
    assert contract_errors("roadmap", data) == []


@pytest.mark.usefixtures("target")
def test_an_invalid_roadmap_lists_its_problems(
    rota: Call, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    push_roadmap(repo, ROADMAP.replace('status = "current"', 'status = "soon"'))
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("roadmap")
    assert code == USAGE
    assert data["error"] == "invalid_roadmap"
    assert data["problems"] == [{"where": "phase[0].status", "reason": "status"}]
    assert contract_errors("roadmap", data) == []


@pytest.mark.usefixtures("target")
def test_roadmap_does_not_fetch(
    rota: Call, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed = push_roadmap(repo)
    other = tmp_path / "other-clone"
    git(tmp_path, "clone", "-q", str(tmp_path / "remote.git"), str(other))
    write(other / "docs" / "roadmap.toml", ROADMAP.replace("M19", "M20"))
    git(other, "commit", "-qam", "newer")
    git(other, "push", "-q", "origin", "main")
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("roadmap")
    assert code == 0, data
    assert data["commit"] == pushed


# rota versions (m-p5-versions, schemas/cli/versions.v1.json)


FAKE_BINARY_TIMEOUT_SEC = 120


def fake_binary(path: Path, output: str) -> Path:
    write(path, f"#!/bin/sh\nprintf '%s\\n' '{output}'\n")
    path.chmod(0o755)
    return path


def versions_setup(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = env.home / "fakebin"
    claude = fake_binary(bin_dir / "claude", "2.1.330 (Claude Code)")
    codex = fake_binary(bin_dir / "codex", "codex-cli 0.171.0")
    fake_binary(bin_dir / "tmux", "tmux 3.8")
    write(
        env.rota_home / "config", f'[agents]\nclaude = "{claude}"\ncodex = "{codex}"\n'
    )
    monkeypatch.setenv("PATH", str(bin_dir))
    # Under concurrent full suites a fresh fake binary took up to 30 s to answer
    # (2026-11-27, #654), past the 10 s production limit.
    monkeypatch.setattr(versions, "VERSION_TIMEOUT_SEC", FAKE_BINARY_TIMEOUT_SEC)


def test_versions_reports_configured_binaries_and_the_contract(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    versions_setup(env, monkeypatch)
    code, data = rota("versions")
    assert code == 0, data
    assert contract_errors("versions", data) == []
    assert list(data)[:2] == ["ok", "schema_version"]
    assert data["agents"]["claude"]["installed"] == "2.1.330"  # type: ignore[index]
    assert data["agents"]["codex"]["installed"] == "0.171.0"  # type: ignore[index]
    assert data["tools"]["tmux"]["installed"] == "3.8"  # type: ignore[index]
    assert data["rota"] == {  # the env hub is not a git clone
        "installed": importlib.metadata.version("rota"),
        "latest": None,
    }
    assert not config.state_db_path(env.rota_home).exists()


def test_versions_without_tmux_on_path_reports_it_unknown(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    versions_setup(env, monkeypatch)
    (env.home / "fakebin" / "tmux").unlink()
    code, data = rota("versions")
    assert code == 0, data
    assert data["tools"]["tmux"]["installed"] is None  # type: ignore[index]
    assert data["tools"]["tmux"]["differs"] is None  # type: ignore[index]


def test_versions_without_agent_paths_reports_them_unknown(
    rota: Call, env: Env
) -> None:
    code, data = rota("versions")
    assert code == 0, data
    assert contract_errors("versions", data) == []
    for agent in ("claude", "codex"):
        assert data["agents"][agent]["installed"] is None  # type: ignore[index]


def test_versions_with_a_bad_config_is_a_config_error(rota: Call, env: Env) -> None:
    write(env.rota_home / "config", "[agents]\nclaude = 5\n")
    code, data = rota("versions")
    assert (code, data["error"], data["schema_version"]) == (USAGE, "config", 1)
    assert contract_errors("versions", data) == []


def test_versions_with_bad_pins_is_a_config_error(rota: Call, env: Env) -> None:
    pins = env.hub / "config" / "pins.toml"
    pins.unlink()
    write(pins, "[claude]\nversion = 1\n")
    code, data = rota("versions")
    assert (code, data["error"], data["schema_version"]) == (USAGE, "config", 1)
    assert contract_errors("versions", data) == []


def test_versions_needs_the_hub(rota: Call, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ROTA_HUB")
    code, data = rota("versions")
    assert_error((code, data), USAGE, "usage")
    assert data["schema_version"] == 1


def test_versions_hands_its_inputs_to_build_report(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    versions_setup(env, monkeypatch)
    calls: list[dict[str, object]] = []

    def fake(**kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {"agents": {}, "rota": {}, "tools": {}}

    monkeypatch.setattr(versions, "build_report", fake)
    code, data = rota("versions")
    assert code == 0, data
    [call] = calls
    assert call["rota_home"] == env.rota_home
    assert call["hub"] == env.hub
    assert call["claude_path"] == env.home / "fakebin" / "claude"
    assert call["codex_path"] == env.home / "fakebin" / "codex"
    assert call["tmux_path"] == env.home / "fakebin" / "tmux"
    assert call["rota_version"] == importlib.metadata.version("rota")


# doctor staleness in rota status (B46, m-doctor-stale)


def record_doctor_run(env: Env, at: datetime) -> None:
    conn = connect(env)
    try:
        store.record_doctor_check(
            conn,
            target="",
            item="disk",
            level=CheckLevel.OK,
            detail=None,
            at=at.isoformat(),
        )
    finally:
        conn.close()


def test_status_reports_a_doctor_that_never_ran(rota: Call) -> None:
    code, data = rota("status")
    assert code == 0, data
    assert data["doctor"] == {"last_at": None, "stale": True}
    assert contract_errors("status", data) == []


def test_status_reports_a_recent_doctor_run(rota: Call, env: Env) -> None:
    at = datetime.now(UTC) - timedelta(minutes=5)
    record_doctor_run(env, at)
    code, data = rota("status")
    assert code == 0, data
    assert data["doctor"] == {"last_at": at.isoformat(), "stale": False}
    assert contract_errors("status", data) == []


def test_status_human_ends_with_the_stale_doctor_line(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    insert(env)
    add_pauses(env, "disk")
    at = datetime.now(UTC) - timedelta(hours=2)
    record_doctor_run(env, at)
    assert main(["status", "--human"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "새 배분 중단: disk"
    assert lines[1].startswith(f"{TASK} pr_open")
    assert lines[-1] == f"doctor 미실행 (마지막 실행: {at.isoformat()})"
    assert len(lines) == 3


def test_status_human_has_no_doctor_line_after_a_recent_run(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    insert(env)
    record_doctor_run(env, datetime.now(UTC) - timedelta(minutes=1))
    assert main(["status", "--human"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith(f"{TASK} pr_open")


def test_status_survives_an_unreadable_doctor_run(rota: Call, env: Env) -> None:
    conn = connect(env)
    try:
        store.record_doctor_check(
            conn, target="", item="disk", level=CheckLevel.OK, detail=None, at="x"
        )
    finally:
        conn.close()
    code, data = rota("status")
    assert code == 0, data
    assert data["doctor"] == {"last_at": None, "stale": True}
    assert contract_errors("status", data) == []


# The recorded Codex model (ADR 0032, m-agent-model-use)


def record_codex_model(env: Env, model: str | None) -> None:
    """Write agents.json with a Codex current record, with or without a model."""
    current: dict[str, object] = {
        "version": "0.171.0",
        "sha256": "c" * 64,
        "path": "/x/agent-mise/data/installs/codex/0.171.0/bin/codex",
        "at": "2026-11-26T00:00:00+00:00",
        "source": "apply",
    }
    if model is not None:
        current["model"] = model
    state = {
        "format": 1,
        "agents": {"codex": {"current": current, "previous": None, "candidate": None}},
    }
    write(env.rota_home / "agents.json", json.dumps(state))


def codex_spec(model: str, *, lane: str = "B") -> str:
    text = spec_text(lane=lane)
    if lane == "D":
        text = text.replace(
            'model = "sonnet"', 'model = "gpt-6.1-sol"\neffort = "medium"'
        )
    assert 'model = "gpt-6.1-sol"' in text
    return text.replace('model = "gpt-6.1-sol"', f'model = "{model}"')


@pytest.mark.usefixtures("target")
def test_prepare_takes_the_recorded_codex_model(rota: Call, env: Env) -> None:
    record_codex_model(env, "gpt-6.2-sol")
    code, data = rota("prepare", str(draft(env, codex_spec("gpt-6.2-sol"))))
    assert code == 0, data
    assert data["state"] == "prepared"


@pytest.mark.usefixtures("target")
@pytest.mark.parametrize("lane", ["B", "D"])
def test_prepare_refuses_another_codex_model(rota: Call, env: Env, lane: str) -> None:
    record_codex_model(env, "gpt-6.2-sol")
    result = rota(
        "prepare", str(draft(env, codex_spec("gpt-6.1-sol", lane=lane))), unchecked=True
    )
    assert_error(result, USAGE, "refused")
    assert "gpt-6.2-sol" in str(result[1]["message"])
    assert not (env.paths.tasks / f"{TASK}.md").exists()
    assert not (env.paths.worktrees / TASK).exists()


@pytest.mark.usefixtures("target")
def test_a_record_without_a_model_means_the_pins_default(rota: Call, env: Env) -> None:
    record_codex_model(env, None)
    result = rota("prepare", str(draft(env, codex_spec("gpt-6.2-sol"))), unchecked=True)
    assert_error(result, USAGE, "refused")
    assert "gpt-6.1-sol" in str(result[1]["message"])
    code, data = rota("prepare", str(draft(env, codex_spec("gpt-6.1-sol"))))
    assert code == 0, data


@pytest.mark.usefixtures("target")
def test_an_unreadable_record_refuses_a_codex_prepare(rota: Call, env: Env) -> None:
    write(env.rota_home / "agents.json", "{not json")
    result = rota("prepare", str(draft(env, codex_spec("gpt-6.1-sol"))), unchecked=True)
    assert_error(result, USAGE, "refused")
    assert not (env.paths.tasks / f"{TASK}.md").exists()


@pytest.mark.usefixtures("target")
def test_a_claude_spec_is_not_compared_with_the_codex_record(
    rota: Call, env: Env
) -> None:
    record_codex_model(env, "gpt-6.2-sol")
    code, data = rota("prepare", str(draft(env, spec_text(lane="C"))))
    assert code == 0, data


@pytest.mark.usefixtures("target")
def test_explore_runs_codex_with_the_recorded_model(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_codex_model(env, "gpt-6.2-sol")
    question = explore_question(env)
    args_file = env.home / "explore-args.json"
    monkeypatch.setenv("ROTA_FAKE_SCENARIO", "review_args")
    monkeypatch.setenv("ROTA_FAKE_ARGS_FILE", str(args_file))
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    rota("explore", str(question))
    argv = json.loads(args_file.read_text(encoding="utf-8"))["argv"]
    assert argv[argv.index("-m") + 1] == "gpt-6.2-sol"
    assert "model_reasoning_effort=medium" in argv


@pytest.mark.usefixtures("target")
def test_an_unreadable_record_refuses_explore(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(env.rota_home / "agents.json", "{not json")
    question = explore_question(env)
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    assert_error(rota("explore", str(question)), USAGE, "refused")


def test_versions_reports_the_models_of_the_records(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    versions_setup(env, monkeypatch)
    record_codex_model(env, "gpt-6.2-sol")
    code, data = rota("versions")
    assert code == 0, data
    agents = data["agents"]
    assert agents["codex"]["models"] == {"model": "gpt-6.2-sol", "source": "record"}
    assert agents["claude"]["models"] is None
    assert contract_errors("versions", data) == []


# Session settings file (ADR 0034)


def record_settings_writes(
    monkeypatch: pytest.MonkeyPatch, terminals: list[FakeTerminal]
) -> list[tuple[Path, Path]]:
    writes: list[tuple[Path, Path]] = []
    real = launcher_module.write_session_settings

    def recorder(hub: Path, root: Path) -> Path:
        writes.append((hub, root))
        terminals[-1].calls.append(("write_settings",))
        return real(hub, root)

    monkeypatch.setattr(launcher_module, "write_session_settings", recorder)
    return writes


@pytest.mark.usefixtures("openable")
def test_open_writes_the_session_settings_just_before_the_main_session(
    rota: Call,
    env: Env,
    terminals: list[FakeTerminal],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes = record_settings_writes(monkeypatch, terminals)
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert writes == [(env.hub, env.paths.root)]
    assert [call[0] for call in terminals[0].calls[:3]] == [
        "has_session",
        "write_settings",
        "open",
    ]
    path = env.paths.root / "claude-settings.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "permissions": {"additionalDirectories": [str(env.paths.root)]}
    }
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.usefixtures("openable")
def test_reattaching_writes_no_session_settings(
    rota: Call, env: Env, terminals: list[FakeTerminal]
) -> None:
    open_options(terminals)["exists"] = True
    code, data = rota("open", TARGET)
    assert code == 0, data
    assert not (env.paths.root / "claude-settings.json").exists()


@pytest.mark.usefixtures("openable")
def test_open_refuses_hub_settings_that_are_not_an_object(
    rota: Call, env: Env, terminals: list[FakeTerminal]
) -> None:
    write(env.hub / "config" / "settings.json", "[]\n")
    assert_error(rota("open", TARGET), USAGE, "refused")
    assert all(call[0] != "open" for t in terminals for call in t.calls)
    assert not (env.paths.root / "claude-settings.json").exists()


# [main] agent and lane_unavailable (technical design 5.6, m-main-agent-config)


@pytest.mark.usefixtures("target")
def test_dispatch_lane_unavailable_for_lane_c_with_a_codex_main(
    rota: Call, env: Env
) -> None:
    commit_tests(prepare(rota, env, spec_text(lane="C")))
    write(env.rota_home / "config", '[main]\nagent = "codex"\n')
    assert_error(rota("dispatch", TASK, unchecked=True), USAGE, "lane_unavailable")
    assert state_of(env) is TaskState.PREPARED


@pytest.mark.usefixtures("target")
def test_dispatch_lane_c_still_works_when_claude_is_configured(
    rota: Call, env: Env
) -> None:
    commit_tests(prepare(rota, env, spec_text(lane="C")))
    write(
        env.rota_home / "config",
        f'[main]\nagent = "codex"\n[agents]\nclaude = "{CLAUDE_BIN}"\n',
    )
    code, data = rota("dispatch", TASK)
    assert code == 0, data
    assert data["state"] == "reserved"


@pytest.mark.usefixtures("target")
def test_dispatch_lane_b_works_with_a_codex_main(rota: Call, env: Env) -> None:
    commit_tests(prepare(rota, env))
    write(env.rota_home / "config", '[main]\nagent = "codex"\n')
    code, data = rota("dispatch", TASK)
    assert code == 0, data
    assert data["state"] == "reserved"


@pytest.mark.usefixtures("target")
def test_main_agent_invalid_is_its_own_error(rota: Call, env: Env) -> None:
    commit_tests(prepare(rota, env))
    write(env.rota_home / "config", '[main]\nagent = "gpt"\n')
    assert_error(rota("dispatch", TASK, unchecked=True), USAGE, "main_agent_invalid")
    assert state_of(env) is TaskState.PREPARED


@pytest.mark.usefixtures("target")
def test_other_config_errors_stay_refused(rota: Call, env: Env) -> None:
    commit_tests(prepare(rota, env))
    write(env.rota_home / "config", '[main]\nagent = "codex"\nx = 1\n')
    assert_error(rota("dispatch", TASK, unchecked=True), USAGE, "refused")


# [merge] mode reaches the waiter (m-merge-user-mode)


@pytest.mark.parametrize("mode", [None, "cloud", "user"])
@pytest.mark.usefixtures("target")
def test_wait_passes_the_merge_mode(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, mode: str | None
) -> None:
    if mode is not None:
        write(config.config_path(env.rota_home), f'[merge]\nmode = "{mode}"\n')
    insert(env, pr_url=URL)
    seen: dict[str, object] = {}

    def fake(
        conn: sqlite3.Connection, task_id: str, **kwargs: object
    ) -> waiter.MergeWaitReport:
        seen.update(kwargs)
        return waiter.MergeWaitReport(
            task_id=task_id,
            state=TaskState.PR_OPEN,
            pr_url=URL,
            pr_state="MERGED",
            merged=True,
            merged_at=None,
            checks=1,
            outcome=waiter.Outcome.MERGED,
            review_label=None,
            failed_checks=(),
            notified=(),
        )

    monkeypatch.setattr(waiter, "wait_for_merge", fake)
    code, data = rota("wait", TASK, "--merged")
    assert code == 0, data
    assert seen["merge_mode"] == (mode or "cloud")


@pytest.mark.usefixtures("pr_session")
def test_wait_pr_passes_the_merge_mode(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(config.config_path(env.rota_home), '[merge]\nmode = "user"\n')
    seen: dict[str, object] = {}

    def fake(
        conn: sqlite3.Connection, pr: str, **kwargs: object
    ) -> waiter.MergeWaitReport:
        seen.update(kwargs)
        return waiter.MergeWaitReport(
            task_id=None,
            state=None,
            pr_url=URL,
            pr_state="MERGED",
            merged=True,
            merged_at=None,
            checks=1,
            outcome=waiter.Outcome.MERGED,
            review_label=None,
            failed_checks=(),
            notified=(),
        )

    monkeypatch.setattr(waiter, "wait_for_pull_request", fake)
    code, data = rota("wait", "--pr", "7", "--merged", unchecked=True)
    assert code == 0, data
    assert seen["merge_mode"] == "user"


# Claude items skipped for a Codex main (technical design 5.6, m-claude-retire)

SKIP_CONFIG = f'[main]\nagent = "codex"\n[agents]\ncodex = "{CODEX_BIN}"\n'
SKIPPED_REPORT = {
    "status": "skipped",
    "reason": "not_configured",
    "current": None,
    "latest": None,
    "candidate": None,
    "checks": [],
    "warnings": [],
}
SKIPPED_CURRENT = {"status": "skipped", "reason": "not_configured", "version": None}


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_skips_claude_for_a_codex_main(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(env.rota_home / "config", SKIP_CONFIG)
    run = fake_run_claude(monkeypatch)
    codex = fake_run_codex(monkeypatch)
    current = fake_current(monkeypatch)
    sent = fake_send(monkeypatch)
    code, data = rota("selfcheck")
    assert code == 0, data
    assert data == {
        "ok": True,
        "claude": SKIPPED_REPORT,
        "codex": CODEX_REPORT.to_json(),
        "current": {"claude": SKIPPED_CURRENT, "codex": CODEX_OK.to_json()},
        "paused": [],
    }
    assert list(data["current"]) == ["claude", "codex"]  # type: ignore[arg-type]
    assert run == [] and current == [] and sent == []
    assert len(codex) == 1
    assert pause_rows(env) == []


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_exit_follows_codex_when_claude_is_skipped(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(env.rota_home / "config", SKIP_CONFIG)
    fake_run_claude(monkeypatch)
    report = CodexReport("error", "state", None, None, None, (), (), False, None)
    fake_run_codex(monkeypatch, report)
    code, data = rota("selfcheck")
    assert code == 20
    assert data["error"] == "selfcheck_error"
    assert data["claude"] == SKIPPED_REPORT


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_with_claude_configured_still_runs_claude(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(
        env.rota_home / "config",
        f'[main]\nagent = "codex"\n{AGENTS_CONFIG}',
    )
    run = fake_run_claude(monkeypatch)
    code, data = rota("selfcheck")
    assert code == 0, data
    assert data["claude"] == CLAUDE_REPORT.to_json()
    assert data["current"] == CURRENTS_OK
    assert len(run) == 1


@pytest.mark.usefixtures("selfcheckable")
@pytest.mark.parametrize(
    "args", [("--apply",), ("--apply", "claude"), ("--rollback", "claude")]
)
def test_selfcheck_refuses_a_claude_switch_when_claude_is_skipped(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    write(env.rota_home / "config", SKIP_CONFIG)
    apply = fake_switch(monkeypatch, "apply_claude", APPLIED)
    rollback = fake_switch(monkeypatch, "rollback_claude", ROLLED_BACK)
    code, data = rota("selfcheck", *args, unchecked=True)
    assert_error((code, data), USAGE, "not_configured")
    assert data["message"] == "Claude 경로가 설정되지 않았습니다."
    assert apply == [] and rollback == []


@pytest.mark.usefixtures("selfcheckable")
def test_selfcheck_still_switches_codex_when_claude_is_skipped(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(env.rota_home / "config", SKIP_CONFIG)
    switch = SwitchReport("applied", None, "0.172.0", "0.171.0", None, ())
    recorder = Recorder(switch)
    monkeypatch.setattr(selfcheck_codex, "apply_codex", recorder)
    code, data = rota("selfcheck", "--apply", "codex")
    assert code == 0, data
    assert data["switch"] == switch.to_json()
    assert len(recorder) == 1


def test_versions_skips_claude_for_a_codex_main(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    versions_setup(env, monkeypatch)
    codex = env.home / "fakebin" / "codex"
    write(
        env.rota_home / "config",
        f'[main]\nagent = "codex"\n[agents]\ncodex = "{codex}"\n',
    )
    code, data = rota("versions")
    assert code == 0, data
    assert contract_errors("versions", data) == []
    claude = data["agents"]["claude"]  # type: ignore[index]
    assert (claude["status"], claude["reason"]) == ("skipped", "not_configured")
    assert claude["installed"] is None and claude["baseline"] is None
    assert data["agents"]["codex"]["installed"] == "0.171.0"  # type: ignore[index]


def test_versions_for_a_claude_main_has_no_skip_status(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    versions_setup(env, monkeypatch)
    code, data = rota("versions")
    assert code == 0, data
    assert "status" not in data["agents"]["claude"]  # type: ignore[operator]
