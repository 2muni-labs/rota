import json
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from rota import launcher, versions
from rota.config import Target
from rota.launcher import (
    AGENT_KEYS,
    BAD_HANDOFF_WARNING,
    HANDOFF_MAX_BYTES,
    HANDOFF_NAME,
    HUB_FETCH_TIMEOUT_SEC,
    HUB_STALE_WARNING,
    HUB_UNCHECKED_WARNING,
    MAIN_MODEL,
    MEMORY_PROMPT,
    NO_HANDOFF_WARNING,
    RESUME_PROMPT,
    SESSION_SETTINGS_NAME,
    HubCheck,
    LaunchError,
    LaunchPlan,
    agents_json,
    build_plan,
    hub_check,
    hub_warnings,
    load_agents,
    parse_agent,
    parse_claude_version,
    resume_prompt,
    selfcheck_warnings,
    session_settings,
    write_session_settings,
)
from rota.selfcheck import CurrentCheck


def test_pinned_values() -> None:
    assert MAIN_MODEL == "opus"


def test_the_fixed_version_check_is_gone() -> None:
    for name in (
        "PINNED_CLAUDE_VERSION",
        "probe_claude_version",
        "version_warning",
        "VersionRunner",
    ):
        assert not hasattr(launcher, name)


# version


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("2.1.319 (Claude Code)\n", "2.1.319"),
        ("  2.2.0 (Claude Code)", "2.2.0"),
        ("2.1.319", "2.1.319"),
        ("", None),
        ("Claude Code 2.1.319", None),
        ("2.1 (Claude Code)", None),
        ("v2.1.319 (Claude Code)", None),
    ],
)
def test_parse_claude_version(output: str, expected: str | None) -> None:
    assert parse_claude_version(output) == expected


# selfcheck warnings

NO_RECORD = (
    "Claude Code 지금 버전 기록이 없어 새 배분을 멈췄습니다. "
    "selfcheck가 초기 기록을 만들면 풀립니다."
)


def ready_warning(version: str) -> str:
    return (
        f"Claude Code {version} 후보가 검증을 통과했습니다. "
        "전환하려면 사용자가 rota selfcheck --apply를 실행하세요."
    )


OK = CurrentCheck("ok", None, "2.1.319")
CODEX_OK = CurrentCheck("ok", None, "0.160.0")


def claude(current: CurrentCheck) -> dict[str, CurrentCheck]:
    return {"claude": current, "codex": CODEX_OK}


def test_an_ok_check_without_a_candidate_has_no_warning() -> None:
    assert selfcheck_warnings(claude(OK), None) == []


def test_a_ready_candidate_is_announced() -> None:
    assert selfcheck_warnings(claude(OK), "2.1.326") == [ready_warning("2.1.326")]


def test_no_record_warns_that_dispatch_is_paused() -> None:
    assert selfcheck_warnings(claude(CurrentCheck("no_record", None, None)), None) == [
        NO_RECORD
    ]


def test_a_mismatch_names_the_reason() -> None:
    current = CurrentCheck("mismatch", "sha256", "2.1.319")
    assert selfcheck_warnings(claude(current), None) == [
        "Claude Code가 마지막 전환 기록과 다릅니다(sha256). 새 배분을 멈췄습니다."
    ]


def test_an_error_names_the_reason() -> None:
    assert selfcheck_warnings(claude(CurrentCheck("error", "state", None)), None) == [
        "Claude Code 버전 기록을 확인하지 못했습니다(state). 새 배분을 멈췄습니다."
    ]


def test_the_ready_warning_follows_the_pause_warning() -> None:
    current = CurrentCheck("mismatch", "path", "2.1.319")
    assert selfcheck_warnings(claude(current), "2.1.326") == [
        "Claude Code가 마지막 전환 기록과 다릅니다(path). 새 배분을 멈췄습니다.",
        ready_warning("2.1.326"),
    ]


# selfcheck_warnings for Codex (m-selfcheck-codex-cli)

CODEX_PATH_HINT = (
    "~/.rota/config의 [agents] codex가 ~/.rota/bin/codex를 가리키는지 확인하세요."
)


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        (
            CurrentCheck("no_record", None, None),
            [
                "Codex 지금 버전 기록이 없어 새 배분을 멈췄습니다. "
                "selfcheck가 초기 기록을 만들면 풀립니다."
            ],
        ),
        (
            CurrentCheck("mismatch", "sha256", "0.160.0"),
            ["Codex가 마지막 전환 기록과 다릅니다(sha256). 새 배분을 멈췄습니다."],
        ),
        (
            CurrentCheck("mismatch", "path", "0.160.0"),
            [
                "Codex가 마지막 전환 기록과 다릅니다(path). 새 배분을 멈췄습니다.",
                CODEX_PATH_HINT,
            ],
        ),
        (
            CurrentCheck("error", "not_configured", None),
            [
                "Codex 버전 기록을 확인하지 못했습니다(not_configured). "
                "새 배분을 멈췄습니다."
            ],
        ),
    ],
)
def test_codex_warnings(current: CurrentCheck, expected: list[str]) -> None:
    assert selfcheck_warnings({"claude": OK, "codex": current}, None) == expected


def test_claude_comes_first_and_the_ready_warning_last() -> None:
    currents = {
        "codex": CurrentCheck("mismatch", "path", "0.160.0"),
        "claude": CurrentCheck("no_record", None, None),
    }
    assert selfcheck_warnings(currents, "2.1.326") == [
        NO_RECORD,
        "Codex가 마지막 전환 기록과 다릅니다(path). 새 배분을 멈췄습니다.",
        CODEX_PATH_HINT,
        ready_warning("2.1.326"),
    ]


def test_a_skipped_codex_gets_no_warning() -> None:
    skipped = CurrentCheck("skipped", "not_configured", None)
    assert selfcheck_warnings({"claude": OK, "codex": skipped}, None) == []


def test_a_missing_agent_is_skipped() -> None:
    only_codex = {"codex": CurrentCheck("no_record", None, None)}
    assert selfcheck_warnings(only_codex, None)[0].startswith("Codex ")
    assert selfcheck_warnings({}, None) == []


# plan


PROBE_AGENT = (
    "---\nname: probe\ndescription: Probe agent.\nmodel: haiku\n"
    'tools: Read, Grep, Glob\n---\n\nSay "it\'s $HOME" twice.\n'
)
PROBE_JSON = {
    "probe": {
        "description": "Probe agent.",
        "prompt": 'Say "it\'s $HOME" twice.',
        "tools": ["Read", "Grep", "Glob"],
        "model": "haiku",
    }
}


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    hub = tmp_path / "hub"
    (hub / "config").mkdir(parents=True)
    (hub / "config" / "settings.json").write_text("{}")
    (hub / "config" / "main.md").write_text("# Main rules\n")
    (hub / "config" / "agents").mkdir()
    (hub / "config" / "agents" / "probe.md").write_text(PROBE_AGENT)
    repo = tmp_path / "repo"
    repo.mkdir()
    return {
        "hub": hub,
        "repo": repo,
        "rota_home": tmp_path / "home" / ".rota",
        "claude": tmp_path / "bin" / "claude",
    }


def target(path: Path) -> Target:
    return Target(
        name="rota",
        path=path,
        github="owner/rota",
        default_branch="main",
        setup_command="uv sync --frozen",
        test_command="pytest",
        lint_command="ruff check .",
    )


def plan(layout: dict[str, Path], **overrides: object) -> launcher.LaunchPlan:
    values: dict[str, object] = {
        "target": target(layout["repo"]),
        "hub": layout["hub"],
        "rota_home": layout["rota_home"],
        "default_rota_home": layout["rota_home"],
        "claude": layout["claude"],
        "selfcheck_warnings": [],
        "dirty": False,
    }
    values.update(overrides)
    return build_plan(**values)  # type: ignore[arg-type]


def test_plan_argv_cwd_env(layout: dict[str, Path]) -> None:
    result = plan(layout)
    assert result.argv == (
        str(layout["claude"]),
        "--model",
        "opus",
        "--settings",
        str(layout["rota_home"] / "rota" / "claude-settings.json"),
        "--append-system-prompt-file",
        str(layout["hub"] / "config" / "main.md"),
        "--agents",
        json.dumps(PROBE_JSON, ensure_ascii=False, sort_keys=True),
        "--remote-control",
    )
    assert json.loads(result.argv[result.argv.index("--agents") + 1]) == PROBE_JSON
    assert result.cwd == layout["repo"]
    assert dict(result.env) == {
        "ROTA_TARGET": "rota",
        "ROTA_HUB": str(layout["hub"]),
    }
    assert result.warnings == ()


def test_plan_never_replaces_the_system_prompt(layout: dict[str, Path]) -> None:
    argv = plan(layout).argv
    assert "--append-system-prompt" not in argv
    assert "--system-prompt" not in argv
    assert "--system-prompt-file" not in argv
    assert argv.count("--append-system-prompt-file") == 1
    assert argv.count("--agents") == 1


def test_plan_sets_rota_home_only_when_not_default(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    other = tmp_path / "sandbox" / "rota"
    result = plan(layout, rota_home=other)
    assert dict(result.env) == {
        "ROTA_TARGET": "rota",
        "ROTA_HUB": str(layout["hub"]),
        "ROTA_HOME": str(other),
    }
    assert result.argv[result.argv.index("--settings") + 1] == str(
        other / "rota" / "claude-settings.json"
    )


def test_plan_puts_selfcheck_warnings_before_dirty(layout: dict[str, Path]) -> None:
    result = plan(layout, selfcheck_warnings=["one", "two"], dirty=True)
    assert len(result.warnings) == 3
    assert result.warnings[:2] == ("one", "two")
    assert result.warnings[2] not in ("one", "two")
    assert result.warnings[2]


def test_plan_passes_selfcheck_warnings(layout: dict[str, Path]) -> None:
    result = plan(layout, selfcheck_warnings=[NO_RECORD])
    assert result.warnings == (NO_RECORD,)


def test_plan_warns_only_on_dirty(layout: dict[str, Path]) -> None:
    result = plan(layout, dirty=True)
    assert len(result.warnings) == 1
    assert result.warnings[0] != NO_RECORD


def test_plan_refuses_a_relative_claude(layout: dict[str, Path]) -> None:
    with pytest.raises(LaunchError):
        plan(layout, claude=Path("claude"))


def test_plan_refuses_without_hook_settings(layout: dict[str, Path]) -> None:
    (layout["hub"] / "config" / "settings.json").unlink()
    with pytest.raises(LaunchError):
        plan(layout)


def test_plan_refuses_a_settings_directory(layout: dict[str, Path]) -> None:
    settings = layout["hub"] / "config" / "settings.json"
    settings.unlink()
    settings.mkdir()
    with pytest.raises(LaunchError):
        plan(layout)


def test_plan_refuses_a_missing_target_directory(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    with pytest.raises(LaunchError):
        plan(layout, target=target(tmp_path / "missing"))


def test_plan_writes_nothing(layout: dict[str, Path], tmp_path: Path) -> None:
    before = sorted(p for p in tmp_path.rglob("*"))
    plan(layout, selfcheck_warnings=[NO_RECORD], dirty=True)
    assert sorted(p for p in tmp_path.rglob("*")) == before
    assert not layout["rota_home"].exists()


def test_the_real_hub_settings_file_exists() -> None:
    hub = Path(__file__).resolve().parents[2]
    assert (hub / "config" / "settings.json").is_file()


# main rules and agent definitions (M16)


@pytest.mark.parametrize("content", [None, "dir", "", " \n\t\n"])
def test_plan_refuses_a_missing_or_empty_main_rules_file(
    layout: dict[str, Path], content: str | None
) -> None:
    main = layout["hub"] / "config" / "main.md"
    main.unlink()
    if content == "dir":
        main.mkdir()
    elif content is not None:
        main.write_text(content)
    with pytest.raises(LaunchError):
        plan(layout)


def test_plan_refuses_unreadable_main_rules(layout: dict[str, Path]) -> None:
    (layout["hub"] / "config" / "main.md").write_bytes(b"\xff\xfe rules")
    with pytest.raises(LaunchError):
        plan(layout)


def test_plan_refuses_a_missing_agents_directory(layout: dict[str, Path]) -> None:
    agents = layout["hub"] / "config" / "agents"
    (agents / "probe.md").unlink()
    agents.rmdir()
    with pytest.raises(LaunchError):
        plan(layout)


def test_plan_refuses_an_agents_file_instead_of_a_directory(
    layout: dict[str, Path],
) -> None:
    agents = layout["hub"] / "config" / "agents"
    (agents / "probe.md").unlink()
    agents.rmdir()
    agents.write_text(PROBE_AGENT)
    with pytest.raises(LaunchError):
        plan(layout)


def test_plan_refuses_an_agents_directory_without_definitions(
    layout: dict[str, Path],
) -> None:
    agents = layout["hub"] / "config" / "agents"
    (agents / "probe.md").unlink()
    (agents / "README.txt").write_text("not a definition\n")
    with pytest.raises(LaunchError):
        plan(layout)


def test_plan_refuses_a_malformed_definition(layout: dict[str, Path]) -> None:
    (layout["hub"] / "config" / "agents" / "probe.md").write_text(
        "---\nname: probe\ndescription: x\ntools: Read\n---\n\n"
    )
    with pytest.raises(LaunchError):
        plan(layout)


def test_plan_writes_nothing_with_definitions(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    plan(layout)
    after = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert after == before


def test_agent_keys() -> None:
    assert frozenset({"name", "description", "model", "tools"}) == AGENT_KEYS


def test_parse_agent_converts_the_front_matter_and_body() -> None:
    assert parse_agent(PROBE_AGENT, stem="probe") == PROBE_JSON["probe"]


def test_parse_agent_strips_keys_values_and_tool_names() -> None:
    text = (
        "---\n name :  probe \ndescription:  A: colon in value  \n"
        "tools:Read ,Grep,  Glob \n---\n\n\n  Line one.\n\nLine two.  \n\n"
    )
    assert parse_agent(text, stem="probe") == {
        "description": "A: colon in value",
        "prompt": "Line one.\n\nLine two.",
        "tools": ["Read", "Grep", "Glob"],
    }


def test_parse_agent_leaves_out_missing_optional_keys() -> None:
    text = "---\nname: probe\ndescription: Probe.\n---\nBody.\n"
    result = parse_agent(text, stem="probe")
    assert result == {"description": "Probe.", "prompt": "Body."}


def test_parse_agent_keeps_a_single_tool_as_a_list() -> None:
    text = "---\nname: probe\ndescription: Probe.\ntools: Read\n---\nBody.\n"
    assert parse_agent(text, stem="probe")["tools"] == ["Read"]


N = "name: probe\n"
D = "description: x\n"
MALFORMED = {
    "empty": "",
    "no-opening": N + D + "---\nBody\n",
    "indented": " ---\n" + N + D + "---\nBody\n",
    "no-closing": "---\n" + N + D + "Body\n",
    "no-body": "---\n" + N + D + "---\n",
    "blank-body": "---\n" + N + D + "---\n \n\t\n",
    "no-colon": "---\nname probe\n" + D + "---\nBody\n",
    "blank-line": "---\n" + N + "\n" + D + "---\nBody\n",
    "key": "---\n" + N + "color: red\n" + D + "---\nB\n",
    "case": "---\n" + N + "Name: probe\n" + D + "---\nB\n",
    "dup": "---\n" + N + N + D + "---\nB\n",
    "empty-value": "---\n" + N + "description: \n---\nBody\n",
    "empty-name": "---\nname:\n" + D + "---\nBody\n",
    "no-name": "---\n" + D + "---\nBody\n",
    "no-description": "---\n" + N + "---\nBody\n",
    "name-stem": "---\nname: other\n" + D + "---\nBody\n",
    "t1": "---\n" + N + D + "tools: Read,\n---\nB\n",
    "t2": "---\n" + N + D + "tools: ,Read\n---\nB\n",
    "t3": "---\n" + N + D + "tools: A, ,B\n---\nB\n",
}


@pytest.mark.parametrize("text", list(MALFORMED.values()), ids=list(MALFORMED))
def test_parse_agent_refuses_malformed_definitions(text: str) -> None:
    with pytest.raises(LaunchError):
        parse_agent(text, stem="probe")


def test_load_agents_reads_md_files_by_name(tmp_path: Path) -> None:
    (tmp_path / "beta.md").write_text("---\nname: beta\ndescription: B.\n---\nB body\n")
    (tmp_path / "alpha.md").write_text(
        "---\nname: alpha\ndescription: A.\n---\nA body\n"
    )
    (tmp_path / "notes.txt").write_text("ignored")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "gamma.md").write_text("---\nname: gamma\ndescription: G.\n---\nG\n")
    agents = load_agents(tmp_path)
    assert list(agents) == ["alpha", "beta"]
    assert agents == {
        "alpha": {"description": "A.", "prompt": "A body"},
        "beta": {"description": "B.", "prompt": "B body"},
    }


def test_load_agents_refuses_a_directory_named_like_a_definition(
    tmp_path: Path,
) -> None:
    (tmp_path / "alpha.md").write_text("---\nname: alpha\ndescription: A.\n---\nA\n")
    (tmp_path / "beta.md").mkdir()
    with pytest.raises(LaunchError):
        load_agents(tmp_path)


def test_load_agents_refuses_one_bad_definition_among_good_ones(
    tmp_path: Path,
) -> None:
    (tmp_path / "alpha.md").write_text("---\nname: alpha\ndescription: A.\n---\nA\n")
    (tmp_path / "beta.md").write_text("---\nname: alpha\ndescription: B.\n---\nB\n")
    with pytest.raises(LaunchError):
        load_agents(tmp_path)


def test_load_agents_refuses_undecodable_bytes(tmp_path: Path) -> None:
    (tmp_path / "alpha.md").write_bytes(
        b"---\nname: alpha\ndescription: \xff\n---\nA\n"
    )
    with pytest.raises(LaunchError):
        load_agents(tmp_path)


@pytest.mark.parametrize("make", ["missing", "file"])
def test_load_agents_refuses_a_non_directory(tmp_path: Path, make: str) -> None:
    directory = tmp_path / "agents"
    if make == "file":
        directory.write_text("x")
    with pytest.raises(LaunchError):
        load_agents(directory)


def test_load_agents_refuses_an_empty_directory(tmp_path: Path) -> None:
    with pytest.raises(LaunchError):
        load_agents(tmp_path)


def test_agents_json_is_sorted_and_keeps_non_ascii() -> None:
    value = {"b": {"prompt": "한국어", "description": "d"}, "a": {"description": "e"}}
    assert agents_json(value) == json.dumps(value, ensure_ascii=False, sort_keys=True)
    assert "한국어" in agents_json(value)


def test_the_real_hub_agents_convert() -> None:
    hub = Path(__file__).resolve().parents[2]
    agents = load_agents(hub / "config" / "agents")
    assert sorted(agents) == ["rota-explorer", "rota-reviewer"]
    for definition in agents.values():
        assert definition["tools"] == ["Read", "Grep", "Glob"]
        assert isinstance(definition["prompt"], str)
        assert definition["prompt"]
    assert agents["rota-explorer"]["model"] == "haiku"
    assert agents["rota-reviewer"]["model"] == "sonnet"
    assert (hub / "config" / "main.md").read_text().strip()


# rota open --resume (ADR 0033)


def test_resume_constants_match_the_design() -> None:
    assert HANDOFF_NAME == "handoff.md"
    assert HANDOFF_MAX_BYTES == 65536
    assert HUB_FETCH_TIMEOUT_SEC == 30
    assert RESUME_PROMPT.format(path="/x/handoff.md") == (
        "새 세션입니다. /x/handoff.md를 읽고, "
        "rota status로 확인한 뒤 작업을 재개하세요."
    )
    assert MEMORY_PROMPT == "새 세션입니다. 메모리에 저장된 작업을 재개하세요."


def test_a_handoff_file_gives_the_resume_prompt(tmp_path: Path) -> None:
    path = tmp_path / HANDOFF_NAME
    path.write_text("x" * HANDOFF_MAX_BYTES, encoding="utf-8")
    assert resume_prompt(tmp_path) == (RESUME_PROMPT.format(path=str(path)), ())


def test_the_handoff_contents_are_not_read(tmp_path: Path) -> None:
    path = tmp_path / HANDOFF_NAME
    path.write_text("secret\n", encoding="utf-8")
    path.chmod(0)
    try:
        prompt, warnings = resume_prompt(tmp_path)
    finally:
        path.chmod(0o600)
    assert prompt == RESUME_PROMPT.format(path=str(path))
    assert warnings == ()


def test_no_handoff_file_resumes_from_memory(tmp_path: Path) -> None:
    assert resume_prompt(tmp_path) == (MEMORY_PROMPT, (NO_HANDOFF_WARNING,))
    assert resume_prompt(tmp_path / "missing") == (MEMORY_PROMPT, (NO_HANDOFF_WARNING,))


def test_an_oversized_handoff_file_resumes_from_memory(tmp_path: Path) -> None:
    (tmp_path / HANDOFF_NAME).write_text(
        "x" * (HANDOFF_MAX_BYTES + 1), encoding="utf-8"
    )
    assert resume_prompt(tmp_path) == (MEMORY_PROMPT, (BAD_HANDOFF_WARNING,))


def test_a_handoff_directory_resumes_from_memory(tmp_path: Path) -> None:
    (tmp_path / HANDOFF_NAME).mkdir()
    assert resume_prompt(tmp_path) == (MEMORY_PROMPT, (BAD_HANDOFF_WARNING,))


def test_a_handoff_symlink_resumes_from_memory(tmp_path: Path) -> None:
    real = tmp_path / "real.md"
    real.write_text("x\n", encoding="utf-8")
    (tmp_path / HANDOFF_NAME).symlink_to(real)
    assert resume_prompt(tmp_path) == (MEMORY_PROMPT, (BAD_HANDOFF_WARNING,))


def test_plan_appends_the_prompt_after_a_separator(layout: dict[str, Path]) -> None:
    base = plan(layout).argv
    result = plan(layout, prompt=MEMORY_PROMPT)
    assert result.argv == (*base, "--", MEMORY_PROMPT)
    assert base[-1] == "--remote-control"


def test_plan_without_a_prompt_is_unchanged(layout: dict[str, Path]) -> None:
    assert plan(layout, prompt=None).argv == plan(layout).argv


def test_plan_refuses_an_empty_prompt(layout: dict[str, Path]) -> None:
    with pytest.raises(LaunchError):
        plan(layout, prompt="")


@pytest.fixture
def git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = t\n\temail = t@example.com\n[init]\n\tdefaultBranch = main\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-11-01T00:00:00+00:00")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-11-01T00:00:00+00:00")


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def commit(repo: Path, name: str) -> None:
    (repo / f"{name}.txt").write_text(name, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", name)


@pytest.fixture
def clones(tmp_path: Path, git_env: None) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    commit(work, "base")
    git(work, "tag", "v0.26.5")
    git(work, "push", "-q", "origin", "main", "v0.26.5")
    hub = tmp_path / "hubclone"
    subprocess.run(["git", "clone", "-q", str(origin), str(hub)], check=True)
    return work, hub


def test_a_matching_hub_reports_its_newest_tag(clones: tuple[Path, Path]) -> None:
    _, hub = clones
    assert hub_check(hub) == HubCheck(head_matches=True, latest="0.26.5")


def test_a_hub_behind_origin_does_not_match_after_the_fetch(
    clones: tuple[Path, Path],
) -> None:
    work, hub = clones
    commit(work, "next")
    git(work, "push", "-q", "origin", "main")
    assert hub_check(hub).head_matches is False
    assert git(hub, "rev-parse", "origin/main") == git(work, "rev-parse", "HEAD")


def test_a_hub_with_a_local_commit_does_not_match(clones: tuple[Path, Path]) -> None:
    _, hub = clones
    commit(hub, "local")
    assert hub_check(hub).head_matches is False


def test_a_failed_fetch_is_unchecked(clones: tuple[Path, Path]) -> None:
    _, hub = clones
    git(hub, "remote", "set-url", "origin", str(hub.parent / "gone.git"))
    assert hub_check(hub).head_matches is None


def test_a_hub_that_is_not_a_repository_is_unchecked(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    assert hub_check(tmp_path / "plain") == HubCheck(head_matches=None, latest=None)


class FakeRun:
    def __init__(self, answers: dict[str, object]) -> None:
        self.answers = answers
        self.calls: list[tuple[list[str], float]] = []

    def __call__(
        self, argv: Sequence[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append((argv, timeout))
        key = " ".join(argv[3:])
        answer = self.answers.get(key, (0, ""))
        if isinstance(answer, BaseException):
            raise answer
        code, out = answer  # type: ignore[misc]
        return subprocess.CompletedProcess(argv, code, out, "")


def test_hub_check_runs_the_exact_commands(tmp_path: Path) -> None:
    run = FakeRun(
        {
            "rev-parse HEAD": (0, "abc\n"),
            "rev-parse origin/main": (0, "abc\n"),
            "tag --list v*": (0, "v0.9.0\nv0.10.0\nx\n"),
        }
    )
    assert hub_check(tmp_path, run=run) == HubCheck(head_matches=True, latest="0.10.0")
    prefix = [versions.GIT, "-C", str(tmp_path)]
    assert run.calls[:3] == [
        ([*prefix, "fetch", "origin", "main"], HUB_FETCH_TIMEOUT_SEC),
        ([*prefix, "rev-parse", "HEAD"], HUB_FETCH_TIMEOUT_SEC),
        ([*prefix, "rev-parse", "origin/main"], HUB_FETCH_TIMEOUT_SEC),
    ]


@pytest.mark.parametrize(
    "answers",
    [
        {"fetch origin main": (1, "")},
        {"fetch origin main": subprocess.TimeoutExpired(["git"], 30)},
        {"fetch origin main": OSError("no git")},
        {"rev-parse HEAD": (128, "")},
        {"rev-parse origin/main": (128, "")},
    ],
)
def test_hub_check_never_raises(tmp_path: Path, answers: dict[str, object]) -> None:
    run = FakeRun(answers)
    assert hub_check(tmp_path, run=run).head_matches is None


def test_a_failed_fetch_skips_the_comparison(tmp_path: Path) -> None:
    run = FakeRun({"fetch origin main": (1, "")})
    hub_check(tmp_path, run=run)
    assert not any("rev-parse" in argv for argv, _ in run.calls)


@pytest.mark.parametrize(
    ("check", "installed", "expected"),
    [
        (HubCheck(head_matches=True, latest=None), "0.26.5", ()),
        (HubCheck(head_matches=True, latest="0.26.5"), "0.26.5", ()),
        (HubCheck(head_matches=True, latest="0.26.4"), "0.26.5", ()),
        (
            HubCheck(head_matches=True, latest="0.27.0"),
            "0.26.5",
            ("설치된 rota 0.26.5가 최신 태그 v0.27.0보다 낮습니다.",),
        ),
        (
            HubCheck(head_matches=True, latest="0.26.10"),
            "0.26.9",
            ("설치된 rota 0.26.9가 최신 태그 v0.26.10보다 낮습니다.",),
        ),
        (HubCheck(head_matches=False, latest=None), "0.26.5", (HUB_STALE_WARNING,)),
        (HubCheck(head_matches=None, latest=None), "0.26.5", (HUB_UNCHECKED_WARNING,)),
        (
            HubCheck(head_matches=False, latest="1.0.0"),
            "0.26.5",
            (HUB_STALE_WARNING, "설치된 rota 0.26.5가 최신 태그 v1.0.0보다 낮습니다."),
        ),
        (HubCheck(head_matches=True, latest="1.0.0"), "0.27.0.dev1", ()),
    ],
)
def test_hub_warnings(
    check: HubCheck, installed: str, expected: tuple[str, ...]
) -> None:
    assert hub_warnings(check, installed) == expected


def test_hub_check_writes_nothing_to_the_environment() -> None:
    before = dict(os.environ)
    hub_check(Path("/nonexistent-hub"), run=FakeRun({"fetch origin main": (1, "")}))
    assert dict(os.environ) == before


# Session settings file (ADR 0034)


def test_session_settings_name() -> None:
    assert SESSION_SETTINGS_NAME == "claude-settings.json"


def test_plan_passes_the_target_settings_file_and_no_add_dir(
    layout: dict[str, Path],
) -> None:
    argv = plan(layout).argv
    assert "--add-dir" not in argv
    assert argv.count("--settings") == 1
    assert argv[argv.index("--settings") + 1] == str(
        layout["rota_home"] / "rota" / SESSION_SETTINGS_NAME
    )


def test_plan_writes_no_file(layout: dict[str, Path]) -> None:
    plan(layout)
    assert not (layout["rota_home"] / "rota" / SESSION_SETTINGS_NAME).exists()


def test_session_settings_adds_the_directory_to_an_empty_object(
    tmp_path: Path,
) -> None:
    text = session_settings("{}", tmp_path / "rt")
    assert text.endswith("\n")
    assert json.loads(text) == {
        "permissions": {"additionalDirectories": [str(tmp_path / "rt")]}
    }


def test_session_settings_keeps_every_other_key_in_order(tmp_path: Path) -> None:
    hub = {
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "x"}]}]},
        "permissions": {"deny": ["Read(~/.rota/secrets/**)"], "allow": []},
        "환경": "값",
    }
    text = session_settings(json.dumps(hub), tmp_path)
    expected = {
        "hooks": hub["hooks"],
        "permissions": {
            "deny": ["Read(~/.rota/secrets/**)"],
            "allow": [],
            "additionalDirectories": [str(tmp_path)],
        },
        "환경": "값",
    }
    assert text == json.dumps(expected, ensure_ascii=False, indent=2) + "\n"


def test_session_settings_appends_to_existing_directories_once(
    tmp_path: Path,
) -> None:
    hub = {"permissions": {"additionalDirectories": ["/a", str(tmp_path)]}}
    assert json.loads(session_settings(json.dumps(hub), tmp_path)) == hub
    hub = {"permissions": {"additionalDirectories": ["/a"]}}
    assert json.loads(session_settings(json.dumps(hub), tmp_path)) == {
        "permissions": {"additionalDirectories": ["/a", str(tmp_path)]}
    }


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        '"x"',
        '{"permissions": []}',
        '{"permissions": {"additionalDirectories": "/a"}}',
        '{"permissions": {"additionalDirectories": [1]}}',
    ],
)
def test_session_settings_refuses_other_shapes(text: str, tmp_path: Path) -> None:
    with pytest.raises(LaunchError):
        session_settings(text, tmp_path)


def test_session_settings_keeps_the_real_hub_settings(tmp_path: Path) -> None:
    real = (Path(__file__).resolve().parents[2] / "config" / "settings.json").read_text(
        encoding="utf-8"
    )
    hub = json.loads(real)
    result = json.loads(session_settings(real, tmp_path))
    assert result["hooks"] == hub["hooks"]
    assert result["permissions"]["deny"] == hub["permissions"]["deny"]
    assert result["permissions"]["additionalDirectories"][-1] == str(tmp_path)


def test_write_session_settings_writes_a_private_file(
    layout: dict[str, Path],
) -> None:
    (layout["hub"] / "config" / "settings.json").write_text('{"hooks": {}}\n')
    target_root = layout["rota_home"] / "rota"
    target_root.mkdir(parents=True)
    path = write_session_settings(layout["hub"], target_root)
    assert path == target_root / SESSION_SETTINGS_NAME
    assert path.read_text(encoding="utf-8") == session_settings(
        '{"hooks": {}}\n', target_root
    )
    assert path.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in target_root.iterdir()) == [SESSION_SETTINGS_NAME]


def test_write_session_settings_replaces_an_old_file(
    layout: dict[str, Path],
) -> None:
    target_root = layout["rota_home"] / "rota"
    target_root.mkdir(parents=True)
    (target_root / SESSION_SETTINGS_NAME).write_text("old")
    write_session_settings(layout["hub"], target_root)
    assert json.loads((target_root / SESSION_SETTINGS_NAME).read_text()) == {
        "permissions": {"additionalDirectories": [str(target_root)]}
    }


def test_write_session_settings_refuses_a_bad_hub_file_and_keeps_the_old_one(
    layout: dict[str, Path],
) -> None:
    target_root = layout["rota_home"] / "rota"
    target_root.mkdir(parents=True)
    (target_root / SESSION_SETTINGS_NAME).write_text("old")
    (layout["hub"] / "config" / "settings.json").write_text("[]")
    with pytest.raises(LaunchError):
        write_session_settings(layout["hub"], target_root)
    assert (target_root / SESSION_SETTINGS_NAME).read_text() == "old"
    (layout["hub"] / "config" / "settings.json").unlink()
    with pytest.raises(LaunchError):
        write_session_settings(layout["hub"], target_root)
    assert sorted(p.name for p in target_root.iterdir()) == [SESSION_SETTINGS_NAME]


def test_write_session_settings_refuses_a_missing_directory(
    layout: dict[str, Path],
) -> None:
    with pytest.raises(LaunchError):
        write_session_settings(layout["hub"], layout["rota_home"] / "missing")


# Codex main home and plan (technical design 5.6, m-codex-home)

import stat as stat_module  # noqa: E402
import tomllib  # noqa: E402

EXPECTED_HOOKS = {
    "hooks": {
        "SessionStart": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "rota hook session-start",
                        "timeout": 30,
                    }
                ]
            }
        ],
        "PreToolUse": [
            {
                "matcher": "^Bash$",
                "hooks": [
                    {
                        "type": "command",
                        "command": "rota hook pre-bash --agent codex || exit 2",
                        "timeout": 10,
                    }
                ],
            },
            {
                "matcher": "^apply_patch$",
                "hooks": [
                    {
                        "type": "command",
                        "command": "rota hook pre-patch || exit 2",
                        "timeout": 10,
                    }
                ],
            },
        ],
        "PostToolUse": [
            {
                "matcher": ".*",
                "hooks": [
                    {
                        "type": "command",
                        "command": "rota hook post-tool-use",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "SubagentStop": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "rota hook subagent-stop",
                        "timeout": 10,
                    }
                ]
            }
        ],
        "Stop": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "rota hook stop --agent codex",
                        "timeout": 10,
                    }
                ]
            }
        ],
        "UserPromptSubmit": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "rota hook user-prompt-submit",
                        "timeout": 10,
                    }
                ]
            }
        ],
        "SessionEnd": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "rota hook session-end",
                        "timeout": 10,
                    }
                ]
            }
        ],
    }
}

EXPECTED_RULES = (
    'prefix_rule(pattern = ["git", "push", ["--force", "-f", "--force-with-lease", '
    '"--force-if-includes"]], decision = "forbidden", '
    'justification = "force push is not allowed")\n'
    'prefix_rule(pattern = ["gh", "pr", "merge"], decision = "forbidden", '
    'justification = "only the user or the review tasks merge")\n'
    'prefix_rule(pattern = ["codex"], decision = "forbidden", '
    'justification = "run Codex through rota")\n'
    'prefix_rule(pattern = ["rota", ["resume", "kill"]], decision = "forbidden", '
    'justification = "only the user resumes or kills a task")\n'
)

MODEL = "gpt-6.2-sol"


def test_codex_constants() -> None:
    assert launcher.CODEX_HOME_NAME == "codex-main"
    assert launcher.CODEX_PROFILE == "main"
    assert launcher.CODEX_EFFORT == "high"
    assert launcher.INSTRUCTIONS_MAX_BYTES == 65536
    assert launcher.CODEX_HOOKS == EXPECTED_HOOKS
    assert launcher.CODEX_RULES == EXPECTED_RULES
    assert issubclass(launcher.InstructionsTooLargeError, LaunchError)
    assert issubclass(launcher.CodexHomeUnsafeError, LaunchError)


def test_the_hooks_use_only_hook_names_rota_knows() -> None:
    from rota import cli

    for groups in EXPECTED_HOOKS["hooks"].values():
        for group in groups:
            for hook in group["hooks"]:
                words = hook["command"].split()
                assert words[:2] == ["rota", "hook"]
                assert words[2] in (*cli._HOOK_NAMES, "pre-patch")


@pytest.fixture
def codex_layout(layout: dict[str, Path], tmp_path: Path) -> dict[str, Path]:
    user_codex = tmp_path / "user-codex"
    user_codex.mkdir()
    return {
        **layout,
        "codex_home": layout["rota_home"] / "codex-main",
        "user_codex": user_codex,
        "codex": tmp_path / "bin" / "codex",
    }


def write_home(codex_layout: dict[str, Path], **overrides: object) -> Path:
    values: dict[str, object] = {
        "codex_home": codex_layout["codex_home"],
        "user_codex_dir": codex_layout["user_codex"],
        "hub": codex_layout["hub"],
        "target": target(codex_layout["repo"]),
        "model": MODEL,
    }
    values.update(overrides)
    launcher.write_codex_home(**values)  # type: ignore[arg-type]
    return codex_layout["codex_home"]


def mode(path: Path) -> int:
    return stat_module.S_IMODE(path.lstat().st_mode)


def files_under(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*")}


def test_codex_home_files_and_modes(codex_layout: dict[str, Path]) -> None:
    home = write_home(codex_layout)
    assert files_under(home) == {
        "auth.json",
        "config.toml",
        "main.config.toml",
        "hooks.json",
        "rules",
        "rules/default.rules",
        "agents",
        "agents/probe.toml",
    }
    assert mode(home) == 0o700
    for name in ("rules", "agents"):
        assert mode(home / name) == 0o700
    for name in (
        "config.toml",
        "main.config.toml",
        "hooks.json",
        "rules/default.rules",
        "agents/probe.toml",
    ):
        assert (home / name).is_file()
        assert not (home / name).is_symlink()
        assert mode(home / name) == 0o600, name


def test_config_toml(codex_layout: dict[str, Path]) -> None:
    home = write_home(codex_layout)
    data = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert data == {
        "model": MODEL,
        "model_reasoning_effort": "high",
        "sandbox_mode": "danger-full-access",
        "approval_policy": "never",
        "features": {"plugins": False},
        "projects": {str(codex_layout["repo"]): {"trust_level": "trusted"}},
        "agents": {
            "probe": {
                "description": "Probe agent.",
                "config_file": str(home / "agents" / "probe.toml"),
            }
        },
    }


def test_agent_toml_is_read_only_with_the_body(codex_layout: dict[str, Path]) -> None:
    home = write_home(codex_layout)
    data = tomllib.loads((home / "agents" / "probe.toml").read_text(encoding="utf-8"))
    assert data == {
        "sandbox_mode": "read-only",
        "developer_instructions": 'Say "it\'s $HOME" twice.',
    }


def test_hooks_and_rules_files(codex_layout: dict[str, Path]) -> None:
    home = write_home(codex_layout)
    assert json.loads((home / "hooks.json").read_text(encoding="utf-8")) == (
        EXPECTED_HOOKS
    )
    assert (home / "rules" / "default.rules").read_text(encoding="utf-8") == (
        EXPECTED_RULES
    )


def profile(home: Path) -> dict[str, object]:
    return tomllib.loads((home / "main.config.toml").read_text(encoding="utf-8"))


def test_profile_holds_main_rules_only_without_a_target_claude_md(
    codex_layout: dict[str, Path],
) -> None:
    home = write_home(codex_layout)
    assert profile(home) == {"developer_instructions": "# Main rules\n"}


def test_profile_appends_the_target_claude_md(codex_layout: dict[str, Path]) -> None:
    (codex_layout["repo"] / "CLAUDE.md").write_text('Target "rules" \\ here\n')
    home = write_home(codex_layout)
    assert profile(home) == {
        "developer_instructions": '# Main rules\n\n\nTarget "rules" \\ here\n'
    }
    assert launcher.main_instructions(
        codex_layout["hub"], target(codex_layout["repo"])
    ) == ('# Main rules\n\n\nTarget "rules" \\ here\n')


def test_a_claude_md_directory_is_not_appended(codex_layout: dict[str, Path]) -> None:
    (codex_layout["repo"] / "CLAUDE.md").mkdir()
    home = write_home(codex_layout)
    assert profile(home) == {"developer_instructions": "# Main rules\n"}


def test_instructions_at_the_limit_are_allowed(codex_layout: dict[str, Path]) -> None:
    main = "# Main rules\n"
    rest = 65536 - len(main.encode()) - 2
    (codex_layout["repo"] / "CLAUDE.md").write_text(
        "한" * (rest // 3) + "x" * (rest % 3)
    )
    text = launcher.main_instructions(codex_layout["hub"], target(codex_layout["repo"]))
    assert len(text.encode("utf-8")) == 65536
    write_home(codex_layout)


def test_instructions_over_the_limit_write_nothing(
    codex_layout: dict[str, Path],
) -> None:
    main = "# Main rules\n"
    rest = 65536 - len(main.encode()) - 2 + 1
    (codex_layout["repo"] / "CLAUDE.md").write_text("x" * rest)
    with pytest.raises(launcher.InstructionsTooLargeError):
        launcher.main_instructions(codex_layout["hub"], target(codex_layout["repo"]))
    with pytest.raises(launcher.InstructionsTooLargeError):
        write_home(codex_layout)
    assert not codex_layout["codex_home"].exists()


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_missing_or_empty_main_rules_write_nothing(
    codex_layout: dict[str, Path], content: str | None
) -> None:
    main = codex_layout["hub"] / "config" / "main.md"
    if content is None:
        main.unlink()
    else:
        main.write_text(content)
    with pytest.raises(LaunchError):
        write_home(codex_layout)
    assert not codex_layout["codex_home"].exists()


def test_a_bad_agent_definition_writes_nothing(codex_layout: dict[str, Path]) -> None:
    (codex_layout["hub"] / "config" / "agents" / "bad.md").write_text("no front matter")
    with pytest.raises(LaunchError):
        write_home(codex_layout)
    assert not codex_layout["codex_home"].exists()


def test_auth_json_is_a_link_to_the_user_codex_auth_never_read(
    codex_layout: dict[str, Path],
) -> None:
    # The link target does not exist: the home is written without reading it.
    home = write_home(codex_layout)
    auth = home / "auth.json"
    assert auth.is_symlink()
    assert os.readlink(auth) == str(codex_layout["user_codex"] / "auth.json")
    assert not (codex_layout["user_codex"] / "auth.json").exists()


def test_an_existing_auth_link_is_kept(codex_layout: dict[str, Path]) -> None:
    home = codex_layout["codex_home"]
    home.mkdir(parents=True)
    elsewhere = codex_layout["user_codex"] / "other-auth.json"
    elsewhere.write_text("secret-token")
    elsewhere.chmod(0o600)
    (home / "auth.json").symlink_to(elsewhere)
    write_home(codex_layout)
    assert os.readlink(home / "auth.json") == str(elsewhere)
    assert elsewhere.read_text() == "secret-token"


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_an_auth_json_that_is_not_a_link_is_refused_before_writing(
    codex_layout: dict[str, Path], kind: str
) -> None:
    home = codex_layout["codex_home"]
    home.mkdir(parents=True)
    if kind == "file":
        (home / "auth.json").write_text("copied")
    else:
        (home / "auth.json").mkdir()
    with pytest.raises(launcher.CodexHomeUnsafeError):
        write_home(codex_layout)
    assert files_under(home) == {"auth.json"}


def test_a_codex_home_symlink_is_refused(
    codex_layout: dict[str, Path], tmp_path: Path
) -> None:
    real = tmp_path / "real-home"
    real.mkdir()
    codex_layout["codex_home"].parent.mkdir(parents=True)
    codex_layout["codex_home"].symlink_to(real)
    with pytest.raises(launcher.CodexHomeUnsafeError):
        write_home(codex_layout)
    assert list(real.iterdir()) == []


def test_a_codex_home_file_is_refused(codex_layout: dict[str, Path]) -> None:
    codex_layout["codex_home"].parent.mkdir(parents=True)
    codex_layout["codex_home"].write_text("x")
    with pytest.raises(launcher.CodexHomeUnsafeError):
        write_home(codex_layout)


def test_rewriting_restores_files_and_fixes_modes(
    codex_layout: dict[str, Path],
) -> None:
    home = write_home(codex_layout)
    before = {
        name: (home / name).read_bytes()
        for name in (
            "config.toml",
            "main.config.toml",
            "hooks.json",
            "agents/probe.toml",
        )
    }
    (home / "config.toml").write_text("tampered = true\n")
    (home / "hooks.json").chmod(0o644)
    home.chmod(0o755)
    (home / "agents" / "stale.toml").write_text('sandbox_mode = "danger-full-access"\n')
    (home / "sessions").mkdir()
    (home / "sessions" / "keep.jsonl").write_text("{}\n")
    write_home(codex_layout)
    for name, content in before.items():
        assert (home / name).read_bytes() == content, name
    assert mode(home) == 0o700
    assert mode(home / "hooks.json") == 0o600
    assert not (home / "agents" / "stale.toml").exists()
    assert (home / "sessions" / "keep.jsonl").read_text() == "{}\n"


def test_the_codex_home_writes_nothing_outside_it(
    codex_layout: dict[str, Path], tmp_path: Path
) -> None:
    before = {
        path
        for path in tmp_path.rglob("*")
        if codex_layout["codex_home"] not in (path, *path.parents)
    }
    write_home(codex_layout)
    after = {
        path
        for path in tmp_path.rglob("*")
        if codex_layout["codex_home"] not in (path, *path.parents)
    }
    # Only the parent directories of the home may be created.
    assert after - before <= set(codex_layout["codex_home"].parents)


def codex_plan(codex_layout: dict[str, Path], **overrides: object) -> LaunchPlan:
    values: dict[str, object] = {
        "target": target(codex_layout["repo"]),
        "hub": codex_layout["hub"],
        "rota_home": codex_layout["rota_home"],
        "default_rota_home": codex_layout["rota_home"],
        "codex": codex_layout["codex"],
        "codex_home": codex_layout["codex_home"],
        "selfcheck_warnings": [],
        "dirty": False,
    }
    values.update(overrides)
    return launcher.build_codex_plan(**values)  # type: ignore[arg-type]


def test_codex_plan_argv_cwd_env(codex_layout: dict[str, Path]) -> None:
    result = codex_plan(codex_layout)
    assert result.argv == (
        str(codex_layout["codex"]),
        "-C",
        str(codex_layout["repo"]),
        "--profile",
        "main",
        "--dangerously-bypass-hook-trust",
        launcher.CODEX_START_PROMPT,
    )
    assert launcher.CODEX_START_PROMPT.startswith("새 세션입니다.")
    assert result.cwd == codex_layout["repo"]
    assert dict(result.env) == {
        "ROTA_TARGET": "rota",
        "ROTA_HUB": str(codex_layout["hub"]),
        "CODEX_HOME": str(codex_layout["codex_home"]),
    }
    assert result.warnings == ()


def test_codex_plan_puts_the_prompt_last(codex_layout: dict[str, Path]) -> None:
    result = codex_plan(codex_layout, prompt="새 세션입니다. 재개하세요.")
    assert result.argv[-2:] == (
        "--dangerously-bypass-hook-trust",
        "새 세션입니다. 재개하세요.",
    )


def test_codex_plan_sets_rota_home_only_when_not_default(
    codex_layout: dict[str, Path], tmp_path: Path
) -> None:
    result = codex_plan(codex_layout, default_rota_home=tmp_path / "default")
    assert result.env["ROTA_HOME"] == str(codex_layout["rota_home"])


def test_codex_plan_warnings(codex_layout: dict[str, Path]) -> None:
    result = codex_plan(codex_layout, selfcheck_warnings=["a", "b"], dirty=True)
    assert result.warnings == ("a", "b", "대상 작업 트리에 미커밋 변경이 있습니다.")


@pytest.mark.parametrize(
    "overrides",
    [
        {"prompt": ""},
        {"codex": Path("bin/codex")},
    ],
)
def test_codex_plan_refusals(
    codex_layout: dict[str, Path], overrides: dict[str, object]
) -> None:
    with pytest.raises(LaunchError):
        codex_plan(codex_layout, **overrides)


def test_codex_plan_refuses_a_missing_target(
    codex_layout: dict[str, Path], tmp_path: Path
) -> None:
    with pytest.raises(LaunchError):
        codex_plan(codex_layout, target=target(tmp_path / "missing"))


def test_codex_plan_writes_nothing(
    codex_layout: dict[str, Path], tmp_path: Path
) -> None:
    before = set(tmp_path.rglob("*"))
    codex_plan(codex_layout)
    assert set(tmp_path.rglob("*")) == before


# wait_for_session_start (m-open-codex)

from rota import store as store_module  # noqa: E402


class Clock:
    def __init__(self, on_sleep: object = None) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if callable(self.on_sleep):
            self.on_sleep(len(self.sleeps))


def start_event(
    db: Path, target_name: str = "rota", kind: str = "session_start"
) -> int:
    conn = store_module.connect(db)
    try:
        return store_module.record_main_event(
            conn,
            kind=kind,
            target=target_name,
            actor="hook",
            at="2026-12-07T00:00:00+00:00",
        )
    finally:
        conn.close()


def wait(db: Path, clock: Clock, *, after_id: int, target_name: str = "rota") -> bool:
    return launcher.wait_for_session_start(
        db,
        target=target_name,
        after_id=after_id,
        timeout=60.0,
        interval=1.0,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


def test_session_start_constants() -> None:
    assert launcher.MAIN_HOOKS_PAUSE == "main_hooks_missing"
    assert launcher.main_hooks_pause("demo") == "main_hooks_missing:demo"
    assert launcher.SESSION_START_TIMEOUT_SEC == 60.0
    assert "60초" in launcher.MAIN_HOOKS_WARNING


def test_an_existing_new_session_start_returns_at_once(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    start_event(db)
    clock = Clock()
    assert wait(db, clock, after_id=0) is True
    assert clock.sleeps == []


def test_a_session_start_that_arrives_later_is_found(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    before = start_event(db)

    def arrive(count: int) -> None:
        if count == 3:
            start_event(db)

    clock = Clock(arrive)
    assert wait(db, clock, after_id=before) is True
    assert clock.sleeps == [1.0, 1.0, 1.0]


def test_old_other_target_or_other_kind_rows_time_out(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    before = start_event(db)
    start_event(db, target_name="other")
    start_event(db, kind="resume_spawned")
    clock = Clock()
    assert wait(db, clock, after_id=before) is False
    assert sum(clock.sleeps) >= 60.0
    assert sum(clock.sleeps) <= 61.0
    assert all(seconds == 1.0 for seconds in clock.sleeps)


def test_the_wait_holds_no_write_lock(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    before = start_event(db)

    def write_while_waiting(count: int) -> None:
        if count == 2:
            # A writer with no busy wait must not find the database locked.
            conn = store_module.connect(db)
            try:
                conn.execute("PRAGMA busy_timeout = 0")
                store_module.record_main_event(
                    conn,
                    kind="session_start",
                    target="rota",
                    actor="hook",
                    at="2026-12-07T00:00:02+00:00",
                )
            finally:
                conn.close()

    clock = Clock(write_while_waiting)
    assert wait(db, clock, after_id=before) is True
