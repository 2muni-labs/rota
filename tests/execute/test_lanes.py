import ast
import inspect
import stat
import sys
from pathlib import Path

import pytest

from rota import lanes, sandbox
from rota.config import Config, Target
from rota.lanes import base, claude
from rota.lanes.base import HubRules, LaneError
from rota.models import Effort, Grade, Lane
from rota.taskfile import TaskSpec

SPEC_TEXT = '+++\nid = "feat-x"\n+++\n\n# Purpose\n\nDo the thing.\n'
LOG_LABEL = "~/.rota/sample/logs/feat-x.log"
THREAD = "01a1a500-74e7-78d2-b6b3-56a6d2a73346"
LIMIT_MESSAGE = "You’ve hit your usage limit. Upgrade to Pro or try again later."
PATTERNS = ("usage limit", "rate limit", "hit your .*limit", "quota")
REPO = Path(__file__).resolve().parents[2]
HUB_ENV = {"PATH": "/usr/bin", "HOME": "/h", "ROTA_HUB": str(REPO)}


def make_spec(lane: Lane = Lane.C, **overrides: object) -> TaskSpec:
    values: dict[str, object] = {
        "id": "feat-x",
        "title": "Add the feature",
        "target": "sample",
        "grade": Grade.L3,
        "lane": lane,
        "model": "claude-sonnet-5-5",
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
        claude_path=tmp_path / "bin" / "claude",
        usage_limit_patterns={"claude": PATTERNS},
    )


def build(
    spec: TaskSpec,
    config: Config,
    environ: dict[str, str] | None = None,
):
    return lanes.build_command(
        spec=spec,
        spec_text=SPEC_TEXT,
        worktree=Path("/", "w", "feat-x"),
        target=make_target(),
        config=config,
        environ=environ if environ is not None else HUB_ENV,
        log_label=LOG_LABEL,
    )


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


@pytest.mark.parametrize("lane", [Lane.B, Lane.D])
def test_lanes_other_than_c_have_no_command(agents: Config, lane: Lane) -> None:
    # Lane B lost its adapter with the Codex lane (ADR 0052).
    with pytest.raises(LaneError, match=f"Unsupported lane: {lane}"):
        build(make_spec(lane), agents)


@pytest.mark.parametrize("lane", [Lane.B, Lane.D])
def test_lanes_other_than_c_have_no_limit_check(
    agents: Config, tmp_path: Path, lane: Lane
) -> None:
    log = tmp_path / "x.log"
    log.write_text("", encoding="utf-8")
    with pytest.raises(LaneError):
        lanes.hit_usage_limit(lane, log, spec_text=SPEC_TEXT, config=agents, environ={})


def test_the_codex_lane_is_gone() -> None:
    import importlib.util

    assert importlib.util.find_spec("rota.lanes.codex") is None
    assert importlib.util.find_spec("rota.proxy") is None
    assert "codex_sandbox" not in inspect.signature(lanes.build_command).parameters
    for name in ("codex_profile", "wrap_codex", "CODEX_TLS_SERVICES"):
        assert not hasattr(sandbox, name)
    # The gate profile still refuses reads of the Codex home.
    assert '(param "HOME") "/.codex"' in sandbox.PROFILE


# Environment


def test_tokens_and_unrelated_variables_do_not_reach_the_agent(agents: Config) -> None:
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
    env = build(make_spec(), agents, environ).env
    assert "secret" not in env.values()
    assert env == {"PATH": "/usr/bin", "HOME": "/h"}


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


@pytest.mark.parametrize("lane", [Lane.C])
def test_prompt_is_the_spec_the_common_rules_and_the_hub_files(
    agents: Config, lane: Lane
) -> None:
    rules = (REPO / "config" / "subagent.md").read_text(encoding="utf-8")
    schema = (REPO / "schemas" / "result.json").read_text(encoding="utf-8")
    prompt = build(make_spec(lane), agents).stdin_text
    assert prompt == expected_prompt(rules, schema)


@pytest.mark.parametrize("lane", [Lane.C])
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


@pytest.mark.parametrize("lane", [Lane.C])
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


@pytest.mark.parametrize("lane", [Lane.C])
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
    assert base.patterns_for(agents, "claude") == PATTERNS
    assert base.patterns_for(agents, "codex") == ()
    assert base.patterns_for(agents, "other") == ()


# Claude judgment


def write_log(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "run.log"
    path.write_text(text, encoding="utf-8")
    return path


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


def test_router_uses_the_claude_patterns(tmp_path: Path) -> None:
    config = Config(usage_limit_patterns={"claude": ("only-claude",)})
    log = tmp_path / "run.log"
    log.write_text("only-claude\n", encoding="utf-8")
    args = {"spec_text": "", "config": config, "environ": {}}
    assert lanes.hit_usage_limit(Lane.C, log, **args) is True


# Conventions


@pytest.mark.parametrize(
    "module", [lanes, base, claude], ids=lambda module: module.__name__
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
