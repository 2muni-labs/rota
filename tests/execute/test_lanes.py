import ast
import json
import stat
import sys
from pathlib import Path

import pytest

from rota import lanes, proxy, sandbox
from rota.config import Config, Target
from rota.lanes import base, claude, codex
from rota.lanes.base import HubRules, LaneCommand, LaneError
from rota.models import Effort, Grade, Lane
from rota.taskfile import TaskSpec

SPEC_TEXT = '+++\nid = "feat-x"\n+++\n\n# Purpose\n\nDo the thing.\n'
LOG_LABEL = "~/.rota/sample/logs/feat-x.log"
THREAD = "01a1a500-74e7-78d2-b6b3-56a6d2a73346"
LIMIT_MESSAGE = "You’ve hit your usage limit. Upgrade to Pro or try again later."
PATTERNS = ("usage limit", "rate limit", "hit your .*limit", "quota")
REPO = Path(__file__).resolve().parents[2]
HUB_ENV = {"PATH": "/usr/bin", "HOME": "/h", "ROTA_HUB": str(REPO)}
PORT = 41000
RUN_TMPDIR = Path("/", "t", "rota-codex-run")
SANDBOX = codex.CodexSandbox(port=PORT, tmpdir=RUN_TMPDIR)
PROXY_VALUE = "http://127.0.0.1:41000"
PROXY_ENV = {name: PROXY_VALUE for name in proxy.PROXY_VARS}


def make_spec(lane: Lane = Lane.B, **overrides: object) -> TaskSpec:
    values: dict[str, object] = {
        "id": "feat-x",
        "title": "Add the feature",
        "target": "sample",
        "grade": Grade.L3,
        "lane": lane,
        "model": "gpt-6.1-sol" if lane is Lane.B else "claude-sonnet-5-5",
        "effort": Effort.HIGH,
        "timeout_min": 45,
        "modify": ("src/**",),
        "read": ("src/**",),
        "verify": ".venv/bin/python -m pytest tests/test_x.py",
        "depends_on": (),
        "body": "# Purpose\n",
    }
    values.update(overrides)
    return TaskSpec(**values)


def make_target(**overrides: object) -> Target:
    values: dict[str, object] = {
        "name": "sample",
        "path": Path("/", "repo"),
        "github": "owner/sample",
        "default_branch": "main",
        "setup_command": "uv sync --frozen",
        "test_command": "uv run --locked pytest",
        "lint_command": "uv run --locked ruff check .",
    }
    values.update(overrides)
    return Target(**values)


@pytest.fixture
def agents(tmp_path: Path) -> Config:
    return Config(
        codex_path=tmp_path / "bin" / "codex",
        claude_path=tmp_path / "bin" / "claude",
        usage_limit_patterns={"codex": PATTERNS, "claude": PATTERNS},
    )


def build(
    spec: TaskSpec,
    config: Config,
    environ: dict[str, str] | None = None,
    codex_sandbox: codex.CodexSandbox | None = SANDBOX,
):
    return lanes.build_command(
        spec=spec,
        spec_text=SPEC_TEXT,
        worktree=Path("/", "w", "feat-x"),
        target=make_target(),
        config=config,
        environ=environ if environ is not None else HUB_ENV,
        log_label=LOG_LABEL,
        codex_sandbox=codex_sandbox,
    )


def inner_codex_argv(config: Config, effort: str = "high") -> list[str]:
    return [
        str(config.codex_path),
        "exec",
        "--json",
        "--disable",
        "hooks",
        "--disable",
        "plugins",
        "-C",
        str(Path("/", "w", "feat-x")),
        "-m",
        "gpt-6.1-sol",
        "-c",
        f"model_reasoning_effort={effort}",
        "--sandbox",
        "danger-full-access",
        "-",
    ]


# Lane B command


def test_lane_b_command_is_exact(agents: Config) -> None:
    command = build(make_spec(), agents)
    assert isinstance(command, LaneCommand)
    assert command.provider == "codex"
    assert command.argv == tuple(
        sandbox.wrap_codex(
            inner_codex_argv(agents),
            executable=sandbox.SANDBOX_EXEC,
            worktree=Path("/", "w", "feat-x"),
            tmpdir=RUN_TMPDIR,
            home=Path("/h"),
            codex_home=Path("/h/.codex"),
            port=PORT,
        )
    )
    assert command.cwd == Path("/", "w", "feat-x")


def test_lane_b_runs_codex_without_its_own_sandbox_under_the_profile(
    agents: Config,
) -> None:
    argv = build(make_spec(), agents).argv
    assert argv[:2] == (sandbox.SANDBOX_EXEC, "-p")
    assert argv[2] == sandbox.codex_profile(port=PORT, codex_home=Path("/h/.codex"))
    assert argv[argv.index("--sandbox") + 1] == "danger-full-access"
    assert "workspace-write" not in argv
    assert "read-only" not in argv
    assert "-o" not in argv


def test_lane_b_needs_the_proxy_sandbox(agents: Config) -> None:
    with pytest.raises(LaneError):
        build(make_spec(), agents, codex_sandbox=None)


def test_lane_c_ignores_the_proxy_sandbox(agents: Config) -> None:
    assert build(make_spec(Lane.C), agents) == build(
        make_spec(Lane.C), agents, codex_sandbox=None
    )


def test_lane_b_sets_the_run_tmpdir_and_the_six_proxy_variables(
    agents: Config,
) -> None:
    environ = {**HUB_ENV, "TMPDIR": "/var/old", "HTTPS_PROXY": "http://evil:1"}
    env = build(make_spec(), agents, environ).env
    assert env == {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "TMPDIR": str(RUN_TMPDIR),
        **PROXY_ENV,
    }


def test_lane_b_uses_the_fake_sandbox_exec_in_fake_mode(
    agents: Config, tmp_path: Path
) -> None:
    environ = {
        **HUB_ENV,
        "ROTA_FAKE_AGENTS": "1",
        "ROTA_FAKE_SANDBOX_EXEC": "/fake/sandbox-exec",
        "ROTA_HUB": str(REPO),
    }
    argv = build(make_spec(), agents, environ).argv
    assert argv[0] == "/fake/sandbox-exec"
    assert str(REPO / "tests" / "fake_agents" / "codex") in argv


def test_lane_b_refuses_a_port_the_profile_refuses(agents: Config) -> None:
    bad = codex.CodexSandbox(port=0, tmpdir=RUN_TMPDIR)
    with pytest.raises(LaneError):
        build(make_spec(), agents, codex_sandbox=bad)


def test_lane_b_passes_the_home_codex_directory_to_the_profile(
    agents: Config,
) -> None:
    environ = {**HUB_ENV, "CODEX_HOME": "/h/.codex"}
    argv = build(make_spec(), agents, environ).argv
    assert argv[2] == sandbox.codex_profile(port=PORT, codex_home=Path("/h/.codex"))


@pytest.mark.parametrize("codex_home", ["/h/codex", "/other/.codex", "/h"])
def test_lane_b_refuses_another_codex_home(agents: Config, codex_home: str) -> None:
    with pytest.raises(LaneError):
        build(make_spec(), agents, {**HUB_ENV, "CODEX_HOME": codex_home})


@pytest.mark.parametrize("home", [None, "", "h", "./h"])
def test_lane_b_needs_an_absolute_home(agents: Config, home: str | None) -> None:
    environ = {"PATH": "/usr/bin", "ROTA_HUB": str(REPO)}
    if home is not None:
        environ["HOME"] = home
    with pytest.raises(LaneError):
        build(make_spec(), agents, environ)


# codex_home


def test_codex_home_is_home_dot_codex() -> None:
    assert codex.codex_home({"HOME": "/h"}) == Path("/h/.codex")


def test_codex_home_accepts_the_same_directory_by_another_name(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(home / ".codex")
    environ = {"HOME": str(home), "CODEX_HOME": str(link)}
    assert codex.codex_home(environ) == home / ".codex"


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"HOME": ""},
        {"HOME": "rel"},
        {"HOME": "/h", "CODEX_HOME": "/h/codex"},
        {"HOME": "/h", "CODEX_HOME": "/x/.codex"},
    ],
)
def test_codex_home_refuses(environ: dict[str, str]) -> None:
    with pytest.raises(LaneError):
        codex.codex_home(environ)


def test_lane_b_never_adds_writable_directories(agents: Config) -> None:
    argv = build(make_spec(), agents).argv
    assert "--add-dir" not in argv
    assert not any("dangerously" in arg for arg in argv)


def test_lane_b_requires_an_effort(agents: Config) -> None:
    with pytest.raises(LaneError):
        build(make_spec(effort=None), agents)


# Lane C command


def test_lane_c_command_is_exact(agents: Config) -> None:
    command = build(make_spec(Lane.C), agents)
    assert command.provider == "claude"
    assert command.argv == (
        str(agents.claude_path),
        "-p",
        "--model",
        "claude-sonnet-5-5",
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        "Read,Edit,Write,Grep,Glob,"
        "Bash(uv run --locked pytest:*),"
        "Bash(uv run --locked ruff check:*),"
        "Bash(.venv/bin/python -m pytest tests/test_x.py:*)",
        "--effort",
        "high",
    )
    assert command.cwd == Path("/", "w", "feat-x")


def test_lane_c_without_an_effort_leaves_out_the_option(agents: Config) -> None:
    assert "--effort" not in build(make_spec(Lane.C, effort=None), agents).argv


def lane_c_tools(agents: Config, *, lint: str, verify: str | None = None) -> list[str]:
    spec = make_spec(Lane.C) if verify is None else make_spec(Lane.C, verify=verify)
    argv = lanes.build_command(
        spec=spec,
        spec_text=SPEC_TEXT,
        worktree=Path("/", "w"),
        target=make_target(test_command="pytest -q", lint_command=lint),
        config=agents,
        environ=HUB_ENV,
        log_label=LOG_LABEL,
    ).argv
    return argv[argv.index("--allowedTools") + 1].split(",")


def test_lane_c_allows_each_part_of_the_hub_lint_command(agents: Config) -> None:
    """m-lane-lint (#870): each && part, without its trailing ' .', in order."""
    lint = (
        ".venv/bin/python -m ruff check . && .venv/bin/python -m ruff format --check ."
    )
    assert lane_c_tools(agents, lint=lint) == [
        "Read",
        "Edit",
        "Write",
        "Grep",
        "Glob",
        "Bash(pytest -q:*)",
        "Bash(.venv/bin/python -m ruff check:*)",
        "Bash(.venv/bin/python -m ruff format --check:*)",
        "Bash(.venv/bin/python -m pytest tests/test_x.py:*)",
    ]


@pytest.mark.parametrize(
    ("lint", "expected"),
    [
        ("ruff check src", ["Bash(ruff check src:*)"]),
        ("  ruff check .  &&  && mypy  ", ["Bash(ruff check:*)", "Bash(mypy:*)"]),
        ("ruff check ./src", ["Bash(ruff check ./src:*)"]),
        ("ruff check..", ["Bash(ruff check..:*)"]),
    ],
)
def test_lane_c_lint_parts_are_trimmed_and_empty_parts_dropped(
    agents: Config, lint: str, expected: list[str]
) -> None:
    assert lane_c_tools(agents, lint=lint)[6:-1] == expected


def test_lane_c_keeps_the_first_of_repeated_commands(agents: Config) -> None:
    tools = lane_c_tools(agents, lint="pytest -q && ruff check .", verify="ruff check")
    assert tools[5:] == ["Bash(pytest -q:*)", "Bash(ruff check:*)"]


@pytest.mark.parametrize("lint", ["ruff check a)b", "ruff, check", "ruff\ncheck"])
def test_lane_c_refuses_a_lint_command_that_breaks_the_tool_list(
    agents: Config, lint: str
) -> None:
    with pytest.raises(LaneError):
        lane_c_tools(agents, lint=lint)


@pytest.mark.parametrize("verify", ["a)b", "a,b", "a\nb"])
def test_lane_c_refuses_commands_that_break_the_tool_list(
    agents: Config, verify: str
) -> None:
    with pytest.raises(LaneError):
        build(make_spec(Lane.C, verify=verify), agents)


def test_lane_c_refuses_a_test_command_that_breaks_the_tool_list(
    agents: Config,
) -> None:
    with pytest.raises(LaneError):
        lanes.build_command(
            spec=make_spec(Lane.C),
            spec_text=SPEC_TEXT,
            worktree=Path("/", "w"),
            target=make_target(test_command="pytest), Bash(rm:*"),
            config=agents,
            environ={},
            log_label=LOG_LABEL,
        )


# Lanes without an adapter


def test_lane_d_has_no_command(agents: Config) -> None:
    with pytest.raises(LaneError):
        build(make_spec(Lane.D), agents)


def test_lane_d_has_no_limit_check(agents: Config, tmp_path: Path) -> None:
    log = tmp_path / "x.log"
    log.write_text("", encoding="utf-8")
    with pytest.raises(LaneError):
        lanes.hit_usage_limit(
            Lane.D, log, spec_text=SPEC_TEXT, config=agents, environ={}
        )


# Environment


@pytest.mark.parametrize("lane", [Lane.B, Lane.C])
def test_tokens_and_unrelated_variables_do_not_reach_the_agent(
    agents: Config, lane: Lane
) -> None:
    extra = {"TMPDIR": str(RUN_TMPDIR), **PROXY_ENV} if lane is Lane.B else {}
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "ROTA_HUB": str(REPO),
        "GH_TOKEN": "secret",
        "GITHUB_TOKEN": "secret",
        "ANTHROPIC_API_KEY": "secret",
        "OPENAI_API_KEY": "secret",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "VIRTUAL_ENV": "/venv",
        "UNRELATED": "x",
    }
    env = build(make_spec(lane), agents, environ).env
    assert "secret" not in env.values()
    assert env == {"PATH": "/usr/bin", "HOME": "/h", **extra}


def test_child_env_keeps_what_the_clis_need() -> None:
    environ = {
        "PATH": "p",
        "HOME": "h",
        "USER": "u",
        "LOGNAME": "l",
        "TMPDIR": "t",
        "LANG": "en",
        "LC_ALL": "en",
        "LC_CTYPE": "en",
        "CODEX_HOME": "c",
        "CLAUDE_CONFIG_DIR": "d",
    }
    assert base.child_env(environ) == environ


def test_child_env_does_not_pass_lc_lookalikes() -> None:
    assert base.child_env({"LCX": "1", "LC": "1", "lc_all": "1"}) == {}


def test_fake_variables_pass_only_in_fake_mode() -> None:
    fake = {"ROTA_FAKE_SCENARIO": "success", "ROTA_FAKE_SLEEP": "1"}
    assert base.child_env(fake) == {}
    assert base.child_env({"ROTA_FAKE_AGENTS": "1", **fake}) == {
        "ROTA_FAKE_AGENTS": "1",
        **fake,
    }


def test_child_env_passes_the_fake_python_only_in_fake_mode() -> None:
    assert base.child_env({"ROTA_FAKE_PYTHON": "p"}) == {}
    assert base.child_env({"ROTA_FAKE_AGENTS": "1", "ROTA_FAKE_PYTHON": "p"}) == {
        "ROTA_FAKE_AGENTS": "1",
        "ROTA_FAKE_PYTHON": "p",
    }


# Prompt


def expected_prompt(rules: str, schema: str) -> str:
    return (
        SPEC_TEXT
        + "\n\nCommon rules:\n"
        + "Write .rota-result.json in the worktree root, conforming to the result "
        "schema below.\n"
        + f"Set task_id to 'feat-x' and log_path to {LOG_LABEL!r}.\n"
        + "Do not run git commit. Do not run commands in the background.\n"
        + "Do not modify files under tests/.\n"
        + "\n"
        + rules
        + "\nResult schema:\n"
        + schema
    )


def write_hub(root: Path, rules: str | None, schema: str | None) -> Path:
    if rules is not None:
        (root / "config").mkdir(parents=True, exist_ok=True)
        (root / "config" / "subagent.md").write_text(rules, encoding="utf-8")
    if schema is not None:
        (root / "schemas").mkdir(parents=True, exist_ok=True)
        (root / "schemas" / "result.json").write_text(schema, encoding="utf-8")
    return root


@pytest.mark.parametrize("lane", [Lane.B, Lane.C])
def test_prompt_is_the_spec_the_common_rules_and_the_hub_files(
    agents: Config, lane: Lane
) -> None:
    rules = (REPO / "config" / "subagent.md").read_text(encoding="utf-8")
    schema = (REPO / "schemas" / "result.json").read_text(encoding="utf-8")
    prompt = build(make_spec(lane), agents).stdin_text
    assert prompt == expected_prompt(rules, schema)


@pytest.mark.parametrize("lane", [Lane.B, Lane.C])
def test_prompt_keeps_the_hub_files_byte_for_byte(
    agents: Config, lane: Lane, tmp_path: Path
) -> None:
    rules = "  Rule one.\n\nRule two, no final newline"
    schema = '\n{"type": "object"}\n\n'
    hub = write_hub(tmp_path / "hub", rules, schema)
    environ = {"PATH": "/usr/bin", "HOME": "/h", "ROTA_HUB": str(hub)}
    prompt = build(make_spec(lane), agents, environ).stdin_text
    assert prompt == expected_prompt(rules, schema)


def test_build_prompt_joins_the_parts_exactly() -> None:
    hub_rules = HubRules(rules="R\n", result_schema="{}\n")
    prompt = base.build_prompt(
        SPEC_TEXT, task_id="feat-x", log_label=LOG_LABEL, hub_rules=hub_rules
    )
    assert prompt == expected_prompt("R\n", "{}\n")


def test_load_hub_rules_reads_both_files_unchanged(tmp_path: Path) -> None:
    hub = write_hub(tmp_path, " rules \n", " {}\n\n")
    assert base.load_hub_rules({"ROTA_HUB": str(hub)}) == HubRules(
        rules=" rules \n", result_schema=" {}\n\n"
    )


def test_load_hub_rules_reads_the_real_hub() -> None:
    loaded = base.load_hub_rules({"ROTA_HUB": str(REPO)})
    assert loaded.rules == (REPO / "config" / "subagent.md").read_text(encoding="utf-8")
    assert loaded.result_schema == (REPO / "schemas" / "result.json").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    "environ",
    [{}, {"ROTA_HUB": ""}, {"ROTA_HUB": "hub"}, {"ROTA_HUB": "./relative/hub"}],
)
def test_load_hub_rules_needs_an_absolute_hub(environ: dict[str, str]) -> None:
    with pytest.raises(LaneError):
        base.load_hub_rules(environ)


@pytest.mark.parametrize(
    ("rules", "schema"),
    [
        (None, "{}"),
        ("rules", None),
        (None, None),
        ("", "{}"),
        ("rules", ""),
        (" \n\t\n", "{}"),
        ("rules", "\n  \n"),
    ],
)
def test_load_hub_rules_refuses_missing_or_blank_files(
    tmp_path: Path, rules: str | None, schema: str | None
) -> None:
    hub = write_hub(tmp_path, rules, schema)
    with pytest.raises(LaneError):
        base.load_hub_rules({"ROTA_HUB": str(hub)})


@pytest.mark.parametrize("which", ["rules", "schema"])
def test_load_hub_rules_refuses_a_directory_or_bad_bytes(
    tmp_path: Path, which: str
) -> None:
    hub = write_hub(tmp_path, "rules", "{}")
    path = (
        hub / "config" / "subagent.md"
        if which == "rules"
        else hub / "schemas" / "result.json"
    )
    path.unlink()
    path.mkdir()
    with pytest.raises(LaneError):
        base.load_hub_rules({"ROTA_HUB": str(hub)})
    path.rmdir()
    path.write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(LaneError):
        base.load_hub_rules({"ROTA_HUB": str(hub)})


@pytest.mark.parametrize("lane", [Lane.B, Lane.C])
@pytest.mark.parametrize("hub", [None, "relative", "missing"])
def test_lanes_refuse_to_build_without_the_hub_files(
    agents: Config, lane: Lane, hub: str | None, tmp_path: Path
) -> None:
    environ = {"PATH": "/usr/bin", "HOME": "/h"}
    if hub == "relative":
        environ["ROTA_HUB"] = "hub"
    elif hub == "missing":
        environ["ROTA_HUB"] = str(tmp_path / "empty-hub")
    with pytest.raises(LaneError):
        build(make_spec(lane), agents, environ)


@pytest.mark.parametrize("lane", [Lane.B, Lane.C])
def test_the_hub_does_not_reach_the_agent_environment(
    agents: Config, lane: Lane
) -> None:
    assert "ROTA_HUB" not in build(make_spec(lane), agents).env


def test_prompt_does_not_put_the_spec_on_the_command_line(agents: Config) -> None:
    command = build(make_spec(), agents)
    assert not any("Do the thing" in arg for arg in command.argv)


# Finding the agent binaries


def test_missing_agent_path_is_refused_without_searching_path(tmp_path: Path) -> None:
    (tmp_path / "codex").write_text("", encoding="utf-8")
    environ = {"PATH": str(tmp_path)}
    with pytest.raises(LaneError):
        base.resolve_agent("codex", None, environ)


def test_configured_path_is_used(tmp_path: Path) -> None:
    assert base.resolve_agent("codex", tmp_path / "x", {}) == tmp_path / "x"


def test_fake_mode_uses_the_hubs_fake_agents(tmp_path: Path) -> None:
    environ = {"ROTA_FAKE_AGENTS": "1", "ROTA_HUB": str(tmp_path)}
    found = base.resolve_agent("claude", tmp_path / "real", environ)
    assert found == tmp_path / "tests" / "fake_agents" / "claude"


@pytest.mark.parametrize(
    "environ", [{"ROTA_FAKE_AGENTS": "1"}, {"ROTA_FAKE_AGENTS": "1", "ROTA_HUB": "rel"}]
)
def test_fake_mode_needs_an_absolute_hub(environ: dict[str, str]) -> None:
    with pytest.raises(LaneError):
        base.resolve_agent("codex", Path("/", "real"), environ)


def test_fake_mode_is_on_only_for_the_value_one(tmp_path: Path) -> None:
    environ = {"ROTA_FAKE_AGENTS": "0", "ROTA_HUB": str(tmp_path)}
    assert base.resolve_agent("codex", tmp_path / "x", environ) == tmp_path / "x"


def test_repository_fake_agents_are_executable() -> None:
    root = Path(__file__).resolve().parents[1] / "fake_agents"
    for name in ("codex", "claude"):
        assert (root / name).stat().st_mode & stat.S_IXUSR


# Limit text


def test_limit_patterns_ignore_case() -> None:
    assert base.matches_limit("QUOTA exceeded", PATTERNS)
    assert base.matches_limit(LIMIT_MESSAGE, PATTERNS)
    assert not base.matches_limit("429 Too Many Requests", PATTERNS)
    assert not base.matches_limit(LIMIT_MESSAGE, ())


def test_tail_ignores_the_echoed_spec_and_old_lines() -> None:
    spec = "Mention quota here.\nAnother line\n"
    assert not base.tail_hits_limit(
        "Mention quota here.\nfinished\n", spec_text=spec, patterns=PATTERNS
    )
    old = "quota\n" + "line\n" * base.LOG_TAIL_LINES
    assert not base.tail_hits_limit(old, spec_text=spec, patterns=PATTERNS)
    recent = "line\n" * 30 + LIMIT_MESSAGE + "\n"
    assert base.tail_hits_limit(recent, spec_text=spec, patterns=PATTERNS)


def test_patterns_for_a_provider(agents: Config) -> None:
    assert base.patterns_for(agents, "codex") == PATTERNS
    assert base.patterns_for(agents, "other") == ()


# Codex structured errors


def jsonl(*events: dict[str, object]) -> str:
    return "".join(json.dumps(event) + "\n" for event in events)


def started(thread: str = THREAD) -> dict[str, object]:
    return {"type": "thread.started", "thread_id": thread}


def failed(message: str) -> list[dict[str, object]]:
    return [
        {"type": "turn.started"},
        {"type": "error", "message": message},
        {"type": "turn.failed", "error": {"message": message}},
    ]


def task_complete(info: object = None, message: str = "m") -> dict[str, object]:
    error = None if info is None else {"message": message, "codex_error_info": info}
    return {
        "timestamp": "2026-11-04T05:20:33.098Z",
        "ordinal": 11,
        "type": "event_msg",
        "payload": {"type": "task_complete", "turn_id": "t", "error": error},
    }


def write_rollout(codex_home: Path, *events: dict[str, object]) -> Path:
    day = codex_home / "sessions" / "2026" / "11" / "04"
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-2026-11-04T14-20-33-{THREAD}.jsonl"
    path.write_text(jsonl(*events), encoding="utf-8")
    return path


def test_thread_id_comes_from_the_first_started_event() -> None:
    log = "Reading additional input from stdin...\n" + jsonl(
        started(), started("ffffffff")
    )
    assert codex.thread_id_from_log(log) == THREAD


@pytest.mark.parametrize(
    "log",
    [
        "",
        "not json\n",
        jsonl({"type": "turn.started"}),
        jsonl({"type": "thread.started"}),
        jsonl({"type": "thread.started", "thread_id": 5}),
        jsonl({"type": "thread.started", "thread_id": "../../etc/passwd"}),
        jsonl({"type": "thread.started", "thread_id": "*"}),
        "[1, 2]\n",
    ],
)
def test_no_usable_thread_id(log: str) -> None:
    assert codex.thread_id_from_log(log) is None


def test_usage_limit_error_is_structured(tmp_path: Path) -> None:
    write_rollout(tmp_path, task_complete("usage_limit_exceeded"))
    assert codex.structured_limit(jsonl(started()), tmp_path) is True


@pytest.mark.parametrize(
    "info",
    [
        "internal_server_error",
        {"response_too_many_failed_attempts": {"http_status_code": 429}},
    ],
)
def test_other_known_errors_are_not_limits(tmp_path: Path, info: object) -> None:
    write_rollout(tmp_path, task_complete(info))
    assert codex.structured_limit(jsonl(started()), tmp_path) is False


def test_the_last_turn_decides(tmp_path: Path) -> None:
    write_rollout(
        tmp_path,
        task_complete("internal_server_error"),
        task_complete("usage_limit_exceeded"),
    )
    assert codex.structured_limit(jsonl(started()), tmp_path) is True
    write_rollout(
        tmp_path,
        task_complete("usage_limit_exceeded"),
        task_complete("internal_server_error"),
    )
    assert codex.structured_limit(jsonl(started()), tmp_path) is False


@pytest.mark.parametrize(
    "events",
    [
        [],
        [task_complete()],
        [task_complete("other")],
        [{"type": "event_msg", "payload": {"type": "task_started"}}],
        [{"type": "event_msg", "payload": "x"}],
        [{"type": "event_msg", "payload": {"type": "task_complete", "error": "x"}}],
    ],
)
def test_rollout_that_cannot_tell_gives_none(
    tmp_path: Path, events: list[dict[str, object]]
) -> None:
    write_rollout(tmp_path, *events)
    assert codex.structured_limit(jsonl(started()), tmp_path) is None


def test_missing_rollout_or_thread_gives_none(tmp_path: Path) -> None:
    assert codex.structured_limit(jsonl(started()), tmp_path) is None
    write_rollout(tmp_path, task_complete("usage_limit_exceeded"))
    assert codex.structured_limit("", tmp_path) is None


def test_broken_rollout_lines_are_skipped(tmp_path: Path) -> None:
    path = write_rollout(tmp_path, task_complete("usage_limit_exceeded"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write("{broken\n[1]\n")
    assert codex.structured_limit(jsonl(started()), tmp_path) is True


def test_rollout_with_invalid_utf8_gives_a_verdict_or_none(tmp_path: Path) -> None:
    path = write_rollout(tmp_path)
    path.write_bytes(b"\xff\xfe\n")
    assert codex.structured_limit(jsonl(started()), tmp_path) is None


# Codex judgment with its fallback


def write_log(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "feat-x.log"
    path.write_text(text, encoding="utf-8")
    return path


def judge(tmp_path: Path, text: str, home: Path | None = None) -> bool:
    return codex.hit_usage_limit(
        write_log(tmp_path, text),
        patterns=PATTERNS,
        environ={"CODEX_HOME": str(home if home is not None else tmp_path / "ch")},
    )


def test_structured_limit_wins_over_the_message(tmp_path: Path) -> None:
    home = tmp_path / "ch"
    write_rollout(home, task_complete("usage_limit_exceeded"))
    assert judge(tmp_path, jsonl(started(), *failed("Something odd")), home) is True


def test_structured_non_limit_wins_over_the_message(tmp_path: Path) -> None:
    home = tmp_path / "ch"
    write_rollout(home, task_complete("internal_server_error"))
    assert judge(tmp_path, jsonl(started(), *failed("usage limit")), home) is False


def test_other_error_falls_back_to_the_message(tmp_path: Path) -> None:
    home = tmp_path / "ch"
    write_rollout(home, task_complete("other"))
    log = jsonl(started(), *failed("stream disconnected: usage limit reached"))
    assert judge(tmp_path, log, home) is True


def test_missing_rollout_falls_back_to_error_and_turn_failed_messages(
    tmp_path: Path,
) -> None:
    assert judge(tmp_path, jsonl(started(), *failed(LIMIT_MESSAGE))) is True
    only_error = jsonl(started(), {"type": "error", "message": LIMIT_MESSAGE})
    assert judge(tmp_path, only_error) is True
    only_failed = jsonl(
        started(), {"type": "turn.failed", "error": {"message": LIMIT_MESSAGE}}
    )
    assert judge(tmp_path, only_failed) is True


def test_agent_text_and_tool_output_never_count(tmp_path: Path) -> None:
    log = jsonl(
        started(),
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "usage limit quota rate limit"},
        },
        {
            "type": "item.completed",
            "item": {"type": "command_execution", "aggregated_output": "quota"},
        },
        {"type": "turn.completed", "usage": {}},
    )
    assert judge(tmp_path, log) is False


def test_non_json_tail_lines_count(tmp_path: Path) -> None:
    log = "Reading additional input from stdin...\nERROR: " + LIMIT_MESSAGE + "\n"
    assert judge(tmp_path, log) is True


def test_old_non_json_lines_do_not_count(tmp_path: Path) -> None:
    log = "quota\n" + "line\n" * base.LOG_TAIL_LINES
    assert judge(tmp_path, log) is False


def test_old_error_events_still_count(tmp_path: Path) -> None:
    log = jsonl(started(), *failed(LIMIT_MESSAGE)) + "line\n" * 50
    assert judge(tmp_path, log) is True


def test_malformed_events_do_not_crash(tmp_path: Path) -> None:
    log = jsonl(
        {"type": "error"},
        {"type": "error", "message": 5},
        {"type": "turn.failed"},
        {"type": "turn.failed", "error": "x"},
        {"type": "turn.failed", "error": {"message": None}},
    )
    assert judge(tmp_path, log) is False


def test_missing_log_is_not_a_limit(tmp_path: Path) -> None:
    assert (
        codex.hit_usage_limit(
            tmp_path / "none.log", patterns=PATTERNS, environ={"HOME": str(tmp_path)}
        )
        is False
    )


def test_codex_home_defaults_to_the_home_directory(tmp_path: Path) -> None:
    write_rollout(tmp_path / ".codex", task_complete("usage_limit_exceeded"))
    log = write_log(tmp_path, jsonl(started()))
    assert (
        codex.hit_usage_limit(log, patterns=(), environ={"HOME": str(tmp_path)}) is True
    )


def test_log_with_invalid_utf8_still_gets_judged(tmp_path: Path) -> None:
    path = tmp_path / "x.log"
    path.write_bytes(b"\xff\xfe\n" + LIMIT_MESSAGE.encode() + b"\n")
    assert codex.hit_usage_limit(path, patterns=PATTERNS, environ={}) is True


# Claude judgment


def test_claude_finds_a_limit_at_the_end_of_the_log(tmp_path: Path) -> None:
    log = write_log(tmp_path, "working\n" + LIMIT_MESSAGE + "\n")
    assert claude.hit_usage_limit(log, spec_text=SPEC_TEXT, patterns=PATTERNS) is True


def test_claude_ignores_the_echoed_spec(tmp_path: Path) -> None:
    spec = "The quota rule.\n"
    log = write_log(tmp_path, "The quota rule.\ndone\n")
    assert claude.hit_usage_limit(log, spec_text=spec, patterns=PATTERNS) is False


def test_claude_missing_log_is_not_a_limit(tmp_path: Path) -> None:
    path = tmp_path / "none.log"
    assert claude.hit_usage_limit(path, spec_text="", patterns=PATTERNS) is False


# Routing


def test_router_uses_each_provider_s_patterns(tmp_path: Path) -> None:
    config = Config(
        usage_limit_patterns={"codex": ("only-codex",), "claude": ("only-claude",)}
    )
    log = write_log(tmp_path, "only-claude\n")
    args = {"spec_text": "", "config": config, "environ": {"CODEX_HOME": str(tmp_path)}}
    assert lanes.hit_usage_limit(Lane.C, log, **args) is True
    assert lanes.hit_usage_limit(Lane.B, log, **args) is False


# Conventions


@pytest.mark.parametrize(
    "module", [lanes, base, codex, claude], ids=lambda module: module.__name__
)
def test_modules_import_only_the_standard_library_and_rota(module: object) -> None:
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))  # type: ignore[attr-defined]
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module is not None
            imported.add(node.module.split(".")[0])
    assert imported - {"rota"} <= sys.stdlib_module_names
    assert "subprocess" not in imported


# Codex review command (m12-review-core, m-codex-review-sandbox)

REVIEW_OUT = Path("/", "o", "logs", "review", "feat-x.1.out")
REVIEW_ENV = {"PATH": "/usr/bin", "HOME": "/h"}


def build_review(
    config: Config,
    environ: dict[str, str] | None = None,
    effort: str = "high",
    run_sandbox: codex.CodexSandbox = SANDBOX,
    output_path: Path = REVIEW_OUT,
) -> LaneCommand:
    return codex.build_review_command(
        worktree=Path("/", "w", "feat-x"),
        prompt="Review this.\n",
        output_path=output_path,
        model="gpt-6.1-sol",
        effort=effort,
        config=config,
        environ=environ if environ is not None else REVIEW_ENV,
        run_sandbox=run_sandbox,
    )


def inner_review_argv(config: Config) -> list[str]:
    return [
        str(config.codex_path),
        "exec",
        "--json",
        "--disable",
        "hooks",
        "--disable",
        "plugins",
        "-C",
        str(Path("/", "w", "feat-x")),
        "-m",
        "gpt-6.1-sol",
        "-c",
        "model_reasoning_effort=high",
        "--sandbox",
        "danger-full-access",
        "-o",
        str(REVIEW_OUT),
        "-",
    ]


def test_review_command_is_exact(agents: Config) -> None:
    command = build_review(agents)
    assert command.provider == "codex"
    assert command.argv == tuple(
        sandbox.wrap_codex(
            inner_review_argv(agents),
            executable=sandbox.SANDBOX_EXEC,
            worktree=Path("/", "w", "feat-x"),
            tmpdir=RUN_TMPDIR,
            home=Path("/h"),
            codex_home=Path("/h/.codex"),
            port=PORT,
            output=REVIEW_OUT,
        )
    )
    assert command.cwd == Path("/", "w", "feat-x")
    assert command.stdin_text == "Review this.\n"
    assert "Review this." not in " ".join(command.argv)


def test_review_command_runs_under_the_review_profile(agents: Config) -> None:
    argv = build_review(agents).argv
    assert argv[:2] == (sandbox.SANDBOX_EXEC, "-p")
    assert argv[2] == sandbox.codex_profile(
        port=PORT, codex_home=Path("/h/.codex"), output=REVIEW_OUT
    )
    assert argv[2] != sandbox.codex_profile(port=PORT, codex_home=Path("/h/.codex"))
    assert argv[argv.index("--sandbox") + 1] == "danger-full-access"
    assert argv[argv.index("-o") + 1] == str(REVIEW_OUT)


def test_review_command_never_writes_outside_its_output(agents: Config) -> None:
    argv = build_review(agents).argv
    assert "workspace-write" not in argv
    assert "read-only" not in argv
    assert "--add-dir" not in argv
    assert "--output-schema" not in argv
    assert f'(literal "{REVIEW_OUT}")' in argv[2]


@pytest.mark.parametrize("effort", ["", "max", "HIGH"])
def test_review_command_refuses_an_unknown_effort(agents: Config, effort: str) -> None:
    with pytest.raises(LaneError):
        build_review(agents, effort=effort)


def test_review_command_passes_only_the_allowed_environment(agents: Config) -> None:
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "CODEX_HOME": "/h/.codex",
        "TMPDIR": "/var/old",
        "HTTPS_PROXY": "http://evil:1",
        "GH_TOKEN": "x",
        "GITHUB_TOKEN": "y",
        "OPENAI_API_KEY": "z",
    }
    assert dict(build_review(agents, environ).env) == {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "CODEX_HOME": "/h/.codex",
        "TMPDIR": str(RUN_TMPDIR),
        **PROXY_ENV,
    }


def test_review_command_uses_the_fake_agent_in_fake_mode(
    agents: Config, tmp_path: Path
) -> None:
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "ROTA_FAKE_AGENTS": "1",
        "ROTA_FAKE_SANDBOX_EXEC": "/fake/sandbox-exec",
        "ROTA_HUB": str(tmp_path),
    }
    argv = build_review(agents, environ).argv
    assert argv[0] == "/fake/sandbox-exec"
    assert str(tmp_path / "tests" / "fake_agents" / "codex") in argv


@pytest.mark.parametrize("codex_home", ["/h/codex", "/other/.codex"])
def test_review_command_refuses_another_codex_home(
    agents: Config, codex_home: str
) -> None:
    with pytest.raises(LaneError):
        build_review(agents, {**REVIEW_ENV, "CODEX_HOME": codex_home})


@pytest.mark.parametrize("home", [None, "h"])
def test_review_command_needs_an_absolute_home(
    agents: Config, home: str | None
) -> None:
    environ = {"PATH": "/usr/bin"}
    if home is not None:
        environ["HOME"] = home
    with pytest.raises(LaneError):
        build_review(agents, environ)


def test_review_command_refuses_a_port_the_profile_refuses(agents: Config) -> None:
    with pytest.raises(LaneError):
        build_review(agents, run_sandbox=codex.CodexSandbox(port=0, tmpdir=RUN_TMPDIR))


def test_review_command_refuses_an_output_the_profile_refuses(
    agents: Config, tmp_path: Path
) -> None:
    with pytest.raises(LaneError):
        build_review(agents, output_path=tmp_path)
    with pytest.raises(LaneError):
        build_review(agents, output_path=Path("/", "o", 'bad"name.out'))


# Isolation from the user's Codex hooks and plugin MCP servers


def test_isolation_arguments_are_the_measured_ones() -> None:
    """Measured on codex-cli 0.160.0: these two flags remove hooks and plugin MCP.

    An unknown feature name is not rejected, so a typo would silently do nothing.
    """
    assert codex.ISOLATION_ARGS == ("--disable", "hooks", "--disable", "plugins")


def test_both_codex_commands_carry_the_isolation_arguments(agents: Config) -> None:
    for argv in (build(make_spec(), agents).argv, build_review(agents).argv):
        start = argv.index("--json") + 1
        assert argv[start : start + 4] == codex.ISOLATION_ARGS


# Command events (ADR 0016, ADR 0028)


def event(kind: str, item_type: str = "command_execution", **item: object) -> str:
    return json.dumps({"type": kind, "item": {"type": item_type, **item}})


def test_command_events_count_completed_command_items() -> None:
    log = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": THREAD}),
            event("item.started", status="in_progress"),
            event("item.completed", status="completed", exit_code=0),
            event("item.started", status="in_progress"),
            event("item.completed", status="failed", exit_code=1),
            event("item.completed", "agent_message", text="done"),
            "not json",
            "[1, 2]",
            json.dumps({"type": "item.completed", "item": "command_execution"}),
            json.dumps({"type": "item.completed"}),
            json.dumps({"type": "turn.completed"}),
        ]
    )
    assert codex.command_events(log) == 2


@pytest.mark.parametrize(
    "log",
    [
        "",
        "plain text only\n",
        json.dumps({"type": "item.started", "item": {"type": "command_execution"}}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message"}}),
    ],
)
def test_command_events_are_zero_without_a_completed_command(log: str) -> None:
    assert codex.command_events(log) == 0


# Fake proxy listener


def test_no_fake_listener_outside_fake_mode() -> None:
    assert codex.fake_proxy_listener({}) is None
    assert codex.fake_proxy_listener({"ROTA_FAKE_AGENTS": "0"}) is None
    assert codex.fake_proxy_listener({"ROTA_FAKE_PROXY": "deny"}) is None


def fake_proxy(
    tmp_path: Path, mode: str | None, *, ready: Path | None = None
) -> proxy.AllowlistProxy:
    environ = {"ROTA_FAKE_AGENTS": "1"}
    if mode is not None:
        environ[codex.FAKE_PROXY_ENV] = mode
    if ready is not None:
        environ[codex.FAKE_READY_ENV] = str(ready)
    factory = codex.fake_proxy_listener(environ)
    assert factory is not None
    return proxy.AllowlistProxy(
        ["chatgpt.com"], tmp_path / "proxy.log", listener_factory=factory
    )


def wait_for(cond, timeout: float = 3.0) -> bool:  # type: ignore[no-untyped-def]
    import time

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


@pytest.mark.parametrize("mode", [None, ""])
def test_the_default_fake_listener_keeps_the_proxy_alive(
    tmp_path: Path, mode: str | None
) -> None:
    import time

    px = fake_proxy(tmp_path, mode)
    try:
        assert px.start() == codex.FAKE_PROXY_PORT
        time.sleep(0.5)
        assert px.alive() is True
        assert px.events() == ()
    finally:
        px.stop()
    assert px.alive() is False


@pytest.mark.parametrize("mode", ["fail", "unknown"])
def test_the_failing_fake_listener_stops_the_start(tmp_path: Path, mode: str) -> None:
    px = fake_proxy(tmp_path, mode)
    with pytest.raises(proxy.ProxyError):
        px.start()
    px.stop()


def test_the_dying_fake_listener_ends_the_proxy(tmp_path: Path) -> None:
    px = fake_proxy(tmp_path, "die")
    try:
        px.start()
        assert wait_for(lambda: not px.alive())
    finally:
        px.stop()


def test_the_ready_env_name_matches_the_fake_agent() -> None:
    assert codex.FAKE_READY_ENV == "ROTA_FAKE_READY"


def test_the_dying_fake_listener_waits_for_the_ready_file(tmp_path: Path) -> None:
    import time

    ready = tmp_path / "ready"
    px = fake_proxy(tmp_path, "die", ready=ready)
    try:
        px.start()
        time.sleep(1.0)
        assert px.alive() is True
        ready.write_text("ready\n", encoding="utf-8")
        assert wait_for(lambda: not px.alive())
    finally:
        px.stop()
    assert px.alive() is False


@pytest.mark.parametrize("mode", ["", "deny"])
def test_a_ready_file_does_not_stop_other_fake_listeners(
    tmp_path: Path, mode: str
) -> None:
    import time

    ready = tmp_path / "ready"
    ready.write_text("ready\n", encoding="utf-8")
    px = fake_proxy(tmp_path, mode, ready=ready)
    try:
        px.start()
        time.sleep(0.5)
        assert px.alive() is True
    finally:
        px.stop()


def test_an_empty_ready_env_keeps_the_timed_die(tmp_path: Path) -> None:
    environ = {
        "ROTA_FAKE_AGENTS": "1",
        codex.FAKE_PROXY_ENV: "die",
        codex.FAKE_READY_ENV: "",
    }
    factory = codex.fake_proxy_listener(environ)
    assert factory is not None
    px = proxy.AllowlistProxy(
        ["chatgpt.com"], tmp_path / "proxy.log", listener_factory=factory
    )
    try:
        px.start()
        assert wait_for(lambda: not px.alive())
    finally:
        px.stop()


def test_the_denying_fake_listener_makes_one_denial(tmp_path: Path) -> None:
    px = fake_proxy(tmp_path, "deny")
    try:
        px.start()
        assert wait_for(lambda: len(px.denials()) == 1)
        denial = px.denials()[0]
        assert (denial.host, denial.port, denial.reason) == (
            "denied.invalid",
            443,
            "host",
        )
        assert px.alive() is True
    finally:
        px.stop()
    assert codex.FAKE_DENIED_REQUEST == b"CONNECT denied.invalid:443 HTTP/1.1\r\n\r\n"
