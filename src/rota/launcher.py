"""Prepare the launch plan and settings for the main session."""

import json
import os
import re
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from rota import latest, selfcheck, store, versions
from rota.config import Target, target_paths

MAIN_MODEL: Final = "opus"
HANDOFF_NAME: Final = "handoff.md"
HANDOFF_MAX_BYTES: Final = 64 * 1024
RESUME_PROMPT: Final = (
    "새 세션입니다. {path}를 읽고, rota status로 확인한 뒤 작업을 재개하세요."
)
MEMORY_PROMPT: Final = "새 세션입니다. 메모리에 저장된 작업을 재개하세요."
NO_HANDOFF_WARNING: Final = "인계 파일이 없어 메모리로 재개합니다."
BAD_HANDOFF_WARNING: Final = "인계 파일을 쓸 수 없어 메모리로 재개합니다."
HUB_UNCHECKED_WARNING: Final = "허브 클론을 origin/main과 비교하지 못했습니다."
HUB_STALE_WARNING: Final = "허브 클론의 HEAD가 origin/main과 다릅니다."
HUB_FETCH_TIMEOUT_SEC: Final = 30
AGENT_KEYS: Final = frozenset({"name", "description", "model", "tools"})
SESSION_SETTINGS_NAME: Final = "claude-settings.json"
CODEX_HOME_NAME: Final = "codex-main"
CODEX_PROFILE: Final = "main"
CODEX_EFFORT: Final = "high"
INSTRUCTIONS_MAX_BYTES: Final = 64 * 1024
MAIN_HOOKS_PAUSE: Final = "main_hooks_missing"
MAIN_HOOKS_WARNING: Final = (
    "Codex 메인의 session_start 훅 기록이 60초 안에 없어 새 배분을 멈췄습니다."
)
SESSION_START_TIMEOUT_SEC: Final = 60.0
# Codex sends SessionStart only with the first prompt (measurement C-M3).
CODEX_START_PROMPT: Final = (
    "새 세션입니다. 메인 규칙의 세션 시작 점검을 하고 "
    "결과를 보고한 뒤 지시를 기다리세요."
)


def main_hooks_pause(target: str) -> str:
    """Return the pause reason of a target whose main hooks did not start."""
    return f"{MAIN_HOOKS_PAUSE}:{target}"


def _codex_hook(command: str, timeout: int = 10) -> dict[str, object]:
    return {"type": "command", "command": command, "timeout": timeout}


# hooks.json of the Codex main (technical design 5.6, "훅").
CODEX_HOOKS: Final[dict[str, object]] = {
    "hooks": {
        "SessionStart": [{"hooks": [_codex_hook("rota hook session-start", 30)]}],
        "PreToolUse": [
            {
                "matcher": "^Bash$",
                "hooks": [_codex_hook("rota hook pre-bash --agent codex || exit 2")],
            },
            {
                "matcher": "^apply_patch$",
                "hooks": [_codex_hook("rota hook pre-patch || exit 2")],
            },
        ],
        "PostToolUse": [
            {"matcher": ".*", "hooks": [_codex_hook("rota hook post-tool-use")]}
        ],
        "SubagentStop": [{"hooks": [_codex_hook("rota hook subagent-stop")]}],
        "Stop": [{"hooks": [_codex_hook("rota hook stop --agent codex")]}],
        "UserPromptSubmit": [{"hooks": [_codex_hook("rota hook user-prompt-submit")]}],
        "SessionEnd": [{"hooks": [_codex_hook("rota hook session-end")]}],
    }
}

# rules/default.rules of the Codex main (technical design 5.6, "규칙 파일").
CODEX_RULES: Final = (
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


class LaunchError(Exception):
    """The main session cannot be launched as asked."""


class InstructionsTooLargeError(LaunchError):
    """The Codex main developer instructions exceed INSTRUCTIONS_MAX_BYTES."""


class CodexHomeUnsafeError(LaunchError):
    """The Codex main home or its auth.json is not what rota expects."""


@dataclass(frozen=True)
class LaunchPlan:
    argv: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str]
    warnings: tuple[str, ...]


def parse_claude_version(output: str) -> str | None:
    words = output.strip().split()
    if words and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", words[0]):
        return words[0]
    return None


def selfcheck_warnings(
    currents: Mapping[str, selfcheck.CurrentCheck], ready: str | None
) -> list[str]:
    warnings: list[str] = []
    for agent, name in (("claude", "Claude Code"), ("codex", "Codex")):
        current = currents.get(agent)
        if current is None:
            continue
        if current.status == "no_record":
            warnings.append(
                f"{name} 지금 버전 기록이 없어 새 배분을 멈췄습니다. "
                "selfcheck가 초기 기록을 만들면 풀립니다."
            )
        elif current.status == "mismatch":
            warnings.append(
                f"{name}가 마지막 전환 기록과 다릅니다({current.reason}). "
                "새 배분을 멈췄습니다."
            )
            if agent == "codex" and current.reason == "path":
                warnings.append(
                    "~/.rota/config의 [agents] codex가 ~/.rota/bin/codex를 "
                    "가리키는지 확인하세요."
                )
        elif current.status == "error":
            warnings.append(
                f"{name} 버전 기록을 확인하지 못했습니다({current.reason}). "
                "새 배분을 멈췄습니다."
            )
    if ready is not None:
        warnings.append(
            f"Claude Code {ready} 후보가 검증을 통과했습니다. "
            "전환하려면 사용자가 rota selfcheck --apply를 실행하세요."
        )
    return warnings


def parse_agent(text: str, *, stem: str) -> dict[str, object]:
    """Convert one agent definition file into its --agents entry."""
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise LaunchError(f"Agent {stem}: missing opening metadata delimiter")
    try:
        closing = lines.index("---", 1)
    except ValueError as exc:
        raise LaunchError(f"Agent {stem}: missing closing metadata delimiter") from exc

    metadata: dict[str, str] = {}
    for line in lines[1:closing]:
        key, separator, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not separator or key not in AGENT_KEYS or key in metadata or not value:
            raise LaunchError(f"Agent {stem}: invalid metadata line")
        metadata[key] = value
    if "name" not in metadata or "description" not in metadata:
        raise LaunchError(f"Agent {stem}: name and description are required")
    if metadata["name"] != stem:
        raise LaunchError(f"Agent {stem}: name must match the file stem")

    prompt = "\n".join(lines[closing + 1 :]).strip()
    if not prompt:
        raise LaunchError(f"Agent {stem}: prompt must not be empty")
    definition: dict[str, object] = {
        "description": metadata["description"],
        "prompt": prompt,
    }
    if "tools" in metadata:
        tools = [tool.strip() for tool in metadata["tools"].split(",")]
        if any(not tool for tool in tools):
            raise LaunchError(f"Agent {stem}: tools must not contain empty items")
        definition["tools"] = tools
    if "model" in metadata:
        definition["model"] = metadata["model"]
    return definition


def load_agents(directory: Path) -> dict[str, dict[str, object]]:
    """Read every *.md agent definition in the directory, by file name."""
    agents: dict[str, dict[str, object]] = {}
    try:
        if not directory.is_dir():
            raise LaunchError(f"Agent definitions directory is missing: {directory}")
        for path in sorted(directory.glob("*.md"), key=lambda path: path.name):
            if not path.is_file():
                raise LaunchError(f"Agent definition must be a regular file: {path}")
            agents[path.stem] = parse_agent(
                path.read_text(encoding="utf-8"), stem=path.stem
            )
    except (OSError, UnicodeError) as exc:
        raise LaunchError(f"Cannot read agent definitions in {directory}") from exc
    if not agents:
        raise LaunchError(f"No agent definitions found in {directory}")
    return agents


def agents_json(agents: Mapping[str, Mapping[str, object]]) -> str:
    """Return the --agents JSON string."""
    return json.dumps(agents, ensure_ascii=False, sort_keys=True)


def _read_main_rules(path: Path) -> str:
    try:
        if not path.is_file():
            raise LaunchError("Hub main rules must be a regular file")
        rules = path.read_text(encoding="utf-8", newline="")
    except (OSError, UnicodeError) as exc:
        raise LaunchError("Cannot read hub main rules") from exc
    if not rules.strip():
        raise LaunchError("Hub main rules must not be empty")
    return rules


def _launch_env(
    target: Target, hub: Path, rota_home: Path, default_rota_home: Path
) -> dict[str, str]:
    env = {"ROTA_TARGET": target.name, "ROTA_HUB": str(hub)}
    if rota_home != default_rota_home:
        env["ROTA_HOME"] = str(rota_home)
    return env


def _launch_warnings(warnings: Sequence[str], dirty: bool) -> tuple[str, ...]:
    if dirty:
        return (*warnings, "대상 작업 트리에 미커밋 변경이 있습니다.")
    return tuple(warnings)


def build_plan(
    *,
    target: Target,
    hub: Path,
    rota_home: Path,
    default_rota_home: Path,
    claude: Path,
    selfcheck_warnings: Sequence[str],
    dirty: bool,
    prompt: str | None = None,
) -> LaunchPlan:
    if prompt == "":
        raise LaunchError("Session prompt must not be empty")
    if not claude.is_absolute():
        raise LaunchError("Claude Code path must be absolute")
    hub_settings = hub / "config" / "settings.json"
    if not hub_settings.is_file():
        raise LaunchError("Hub hook settings file is missing")
    if not target.path.is_dir():
        raise LaunchError("Target path must be an existing directory")

    main = hub / "config" / "main.md"
    _read_main_rules(main)
    agents = load_agents(hub / "config" / "agents")

    argv = (
        str(claude),
        "--model",
        MAIN_MODEL,
        "--settings",
        str(target_paths(rota_home, target.name).root / SESSION_SETTINGS_NAME),
        "--append-system-prompt-file",
        str(main),
        "--agents",
        agents_json(agents),
        "--remote-control",
    )
    if prompt is not None:
        argv += ("--", prompt)
    return LaunchPlan(
        argv=argv,
        cwd=target.path,
        env=_launch_env(target, hub, rota_home, default_rota_home),
        warnings=_launch_warnings(selfcheck_warnings, dirty),
    )


def session_settings(hub_settings: str, extra_dir: Path) -> str:
    """Return the hub settings JSON with extra_dir added to additionalDirectories."""
    try:
        settings = json.loads(hub_settings)
    except (ValueError, RecursionError) as exc:
        raise LaunchError("Cannot parse hub hook settings") from exc
    if not isinstance(settings, dict):
        raise LaunchError("Hub hook settings must be a JSON object")
    permissions = settings.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        raise LaunchError("Hub hook settings permissions must be a JSON object")
    directories = permissions.setdefault("additionalDirectories", [])
    if not isinstance(directories, list) or not all(
        isinstance(directory, str) for directory in directories
    ):
        raise LaunchError("Hub hook settings additionalDirectories must list strings")
    directory = str(extra_dir)
    if directory not in directories:
        directories.append(directory)
    return json.dumps(settings, ensure_ascii=False, indent=2) + "\n"


def _write_private_text(path: Path, content: str) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_session_settings(hub: Path, root: Path) -> Path:
    """Write the session settings file of a target root and return its path."""
    try:
        hub_settings = (hub / "config" / "settings.json").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LaunchError("Cannot read hub hook settings") from exc
    content = session_settings(hub_settings, root)
    path = root / SESSION_SETTINGS_NAME
    try:
        _write_private_text(path, content)
    except (OSError, UnicodeError) as exc:
        raise LaunchError("Cannot write session settings") from exc
    return path


def resume_prompt(target_root: Path) -> tuple[str, tuple[str, ...]]:
    """Return the first prompt of a resumed session and its warnings."""
    path = target_root / HANDOFF_NAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        return MEMORY_PROMPT, (NO_HANDOFF_WARNING,)
    except OSError:
        return MEMORY_PROMPT, (BAD_HANDOFF_WARNING,)
    if not stat.S_ISREG(info.st_mode) or info.st_size > HANDOFF_MAX_BYTES:
        return MEMORY_PROMPT, (BAD_HANDOFF_WARNING,)
    return RESUME_PROMPT.format(path=str(path)), ()


@dataclass(frozen=True, slots=True, kw_only=True)
class HubCheck:
    """Whether the hub clone matches origin/main, and its newest version tag."""

    head_matches: bool | None
    latest: str | None


def hub_check(
    hub: Path,
    *,
    run: Callable[
        [Sequence[str], float], subprocess.CompletedProcess[str]
    ] = selfcheck.run_command,
) -> HubCheck:
    """Fetch origin main and compare the hub clone's HEAD with origin/main."""

    def git(*args: str) -> str | None:
        try:
            result = run([versions.GIT, "-C", str(hub), *args], HUB_FETCH_TIMEOUT_SEC)
        except OSError, subprocess.TimeoutExpired, ValueError:
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    head_matches = None
    if git("fetch", "origin", "main") is not None:
        head = git("rev-parse", "HEAD")
        origin_main = git("rev-parse", "origin/main")
        if head is not None and origin_main is not None:
            head_matches = head == origin_main
    try:
        newest = versions.rota_latest(hub, run=run)
    except ValueError:
        newest = None
    return HubCheck(head_matches=head_matches, latest=newest)


def hub_warnings(check: HubCheck, installed: str) -> tuple[str, ...]:
    """Return the warnings rota open shows for a hub check."""
    warnings: list[str] = []
    if check.head_matches is None:
        warnings.append(HUB_UNCHECKED_WARNING)
    elif not check.head_matches:
        warnings.append(HUB_STALE_WARNING)
    if (
        check.latest is not None
        and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", installed)
        and latest.compare_versions(check.latest, installed) > 0
    ):
        warnings.append(
            f"설치된 rota {installed}가 최신 태그 v{check.latest}보다 낮습니다."
        )
    return tuple(warnings)


def main_instructions(hub: Path, target: Target) -> str:
    """Return the Codex main developer instructions (technical design 5.6)."""
    instructions = _read_main_rules(hub / "config" / "main.md")
    target_rules = target.path / "CLAUDE.md"
    try:
        if target_rules.is_file(follow_symlinks=False):
            instructions += "\n\n" + target_rules.read_text(
                encoding="utf-8", newline=""
            )
    except (OSError, UnicodeError) as exc:
        raise LaunchError("Cannot read target CLAUDE.md") from exc
    if len(instructions.encode("utf-8")) > INSTRUCTIONS_MAX_BYTES:
        raise InstructionsTooLargeError("Codex main instructions exceed 64 KiB")
    return instructions


def _toml_string(value: str) -> str:
    # TOML basic strings also require DEL to be escaped.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007F")


def _check_codex_directory(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise CodexHomeUnsafeError(f"Expected a directory for the Codex main: {path}")


def _has_codex_auth_link(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISLNK(mode):
        raise CodexHomeUnsafeError("Codex main auth.json must be a symbolic link")
    return True


def write_codex_home(
    *, codex_home: Path, user_codex_dir: Path, hub: Path, target: Target, model: str
) -> None:
    """Write the dedicated CODEX_HOME of the Codex main (technical design 5.6)."""
    instructions = main_instructions(hub, target)
    agents = load_agents(hub / "config" / "agents")

    auth = codex_home / "auth.json"
    rules_dir = codex_home / "rules"
    agents_dir = codex_home / "agents"
    config = [
        f"model = {_toml_string(model)}\n",
        f"model_reasoning_effort = {_toml_string(CODEX_EFFORT)}\n",
        'sandbox_mode = "danger-full-access"\n',
        'approval_policy = "never"\n',
        "\n[features]\nplugins = false\n",
        f'\n[projects.{_toml_string(str(target.path))}]\ntrust_level = "trusted"\n',
    ]
    files = {
        codex_home / f"{CODEX_PROFILE}.config.toml": (
            f"developer_instructions = {_toml_string(instructions)}\n"
        ),
        codex_home / "hooks.json": json.dumps(CODEX_HOOKS, indent=2) + "\n",
        rules_dir / "default.rules": CODEX_RULES,
    }
    for name, agent in agents.items():
        path = agents_dir / f"{name}.toml"
        description = _toml_string(cast(str, agent["description"]))
        prompt = _toml_string(cast(str, agent["prompt"]))
        config.extend(
            (
                f"\n[agents.{_toml_string(name)}]\n",
                f"description = {description}\n",
                f"config_file = {_toml_string(str(path))}\n",
            )
        )
        files[path] = f'sandbox_mode = "read-only"\ndeveloper_instructions = {prompt}\n'

    try:
        _check_codex_directory(codex_home)
        has_auth = _has_codex_auth_link(auth)
        _check_codex_directory(rules_dir)
        _check_codex_directory(agents_dir)

        codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        codex_home.chmod(0o700, follow_symlinks=False)
        if not has_auth:
            try:
                auth.symlink_to((user_codex_dir / "auth.json").absolute())
            except FileExistsError:
                _has_codex_auth_link(auth)
        for directory in (rules_dir, agents_dir):
            directory.mkdir(mode=0o700, exist_ok=True)
            directory.chmod(0o700, follow_symlinks=False)

        for path, content in files.items():
            _write_private_text(path, content)
        for path in agents_dir.glob("*.toml"):
            if path not in files and not path.is_dir(follow_symlinks=False):
                path.unlink(missing_ok=True)
        _write_private_text(codex_home / "config.toml", "".join(config))
    except (OSError, UnicodeError) as exc:
        raise LaunchError("Cannot write Codex main home") from exc


def build_codex_plan(
    *,
    target: Target,
    hub: Path,
    rota_home: Path,
    default_rota_home: Path,
    codex: Path,
    codex_home: Path,
    selfcheck_warnings: Sequence[str],
    dirty: bool,
    prompt: str | None = None,
) -> LaunchPlan:
    """Return the launch plan of the Codex main (technical design 5.6)."""
    if prompt == "":
        raise LaunchError("Session prompt must not be empty")
    if not codex.is_absolute():
        raise LaunchError("Codex path must be absolute")
    if not target.path.is_dir():
        raise LaunchError("Target path must be an existing directory")

    argv = (
        str(codex),
        "-C",
        str(target.path),
        "--profile",
        CODEX_PROFILE,
        "--dangerously-bypass-hook-trust",
        CODEX_START_PROMPT if prompt is None else prompt,
    )
    env = _launch_env(target, hub, rota_home, default_rota_home)
    env["CODEX_HOME"] = str(codex_home)
    return LaunchPlan(
        argv=argv,
        cwd=target.path,
        env=env,
        warnings=_launch_warnings(selfcheck_warnings, dirty),
    )


def wait_for_session_start(
    db_path: Path,
    *,
    target: str,
    after_id: int,
    timeout: float = SESSION_START_TIMEOUT_SEC,
    interval: float = 1.0,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Wait until the target's new session records session_start (5.6)."""
    deadline = monotonic() + timeout
    while True:
        expired = monotonic() >= deadline
        with closing(store.connect(db_path)) as conn:
            if store.session_started(conn, target=target, after_id=after_id):
                return True
        if expired:
            return False
        sleep(interval)
