"""ROTA_HOME paths, target registration and the ~/.rota/config file."""

import ipaddress
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from rota.redact import RedactionError, redact

RESERVED_TARGET_NAMES = frozenset({"bin", "secrets", "config", "state.db"})
MARKER_FILE = ".rota-target.toml"
GATE_TIMEOUT_DEFAULT_MIN = 30
GATE_TIMEOUT_MAX_MIN = 120
SELFCHECK_MIN_AGE_DEFAULT_DAYS = 3
SELFCHECK_MIN_AGE_MAX_DAYS = 90
WORKSPACE_DEFAULT_PORT = 8443
# The Tailscale address ranges. The pipeline never imports rota.workspace, so
# the server keeps its own copy of these (auth.TAILSCALE_NETWORKS).
_TAILSCALE_NETWORKS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)
_HOST_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
MERGE_MODES: Final = ("cloud", "user")


class ConfigError(Exception):
    """A configuration file or value is invalid."""


class MainAgentInvalidError(ConfigError):
    """[main] agent is not "claude" or "codex"."""


class TargetNameError(ConfigError):
    """A target name is invalid or collides with another target."""


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetPaths:
    """Runtime paths of one target."""

    root: Path
    tasks: Path
    results: Path
    reviews: Path
    logs: Path
    worktrees: Path
    todo: Path
    plans: Path

    def review_path(self, task_id: str, attempt: int | None = None) -> Path:
        """Return the current review, or the one archived for an attempt."""
        validate_task_id(task_id)
        if attempt is None:
            return self.reviews / f"{task_id}.json"
        _positive_integer(attempt)
        return self.reviews / "attempts" / f"{task_id}.{attempt}.json"

    def triage_path(self, task_id: str, attempt: int | None = None) -> Path:
        """Return the current triage file, or the one archived for an attempt."""
        validate_task_id(task_id)
        if attempt is None:
            return self.reviews / f"{task_id}.triage.md"
        _positive_integer(attempt)
        return self.reviews / "attempts" / f"{task_id}.{attempt}.triage.md"


@dataclass(frozen=True, slots=True, kw_only=True)
class SelectGroup:
    """One test group of a target: what selects it and how it runs."""

    name: str
    sources: tuple[str, ...] = ()
    tests: tuple[str, ...]
    command: str
    also: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class SelectConfig:
    """A target's test groups, by name, and its selection settings."""

    groups: tuple[SelectGroup, ...]
    import_roots: tuple[str, ...] = ()
    full_paths: tuple[str, ...] = ()
    ignore_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class Target:
    """One entry of targets.toml."""

    name: str
    path: Path
    github: str
    default_branch: str
    setup_command: str
    test_command: str
    lint_command: str
    collect_command: str | None = None
    shared_paths: tuple[str, ...] = ()
    safety_paths: tuple[str, ...] = ()
    test_select: SelectConfig | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Limits:
    """Concurrent run limits."""

    total: int = 3
    lane_b: int = 3
    lane_a: int = 2


# Settings removed by ADR 0052, in the order rota doctor reports them.
OBSOLETE_CONFIG_KEYS: tuple[str, ...] = (
    "agents.codex",
    "agents.mise",
    "limits.lane_b",
    "usage_limit_patterns.codex",
    "main.agent",
    "merge.mode",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkspaceConfig:
    """The [workspace] table: what rota workspace serve passes to the server."""

    address: str
    host: str
    port: int
    cert_file: Path
    key_file: Path
    allow_list: Path


@dataclass(frozen=True, slots=True, kw_only=True)
class Config:
    """Contents of ~/.rota/config."""

    terminal_backend: str = "tmux"
    retention_days: int = 30
    reservation_ttl_min: int = 10
    limits: Limits = field(default_factory=Limits)
    notify_config_obsolete: bool = False
    obsolete_config_keys: tuple[str, ...] = ()
    codex_path: Path | None = None
    claude_path: Path | None = None
    mise_path: Path | None = None
    usage_limit_patterns: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    disk_warn_gb: int = 10
    disk_fail_gb: int = 2
    tailscale_path: Path | None = None
    gate_timeout_min: int = GATE_TIMEOUT_DEFAULT_MIN
    selfcheck_min_age_days: int = SELFCHECK_MIN_AGE_DEFAULT_DAYS
    selfcheck_hold: tuple[str, ...] = ()
    upgrade_auto: bool = True
    workspace: WorkspaceConfig | None = None
    main_agent: str = "claude"
    merge_mode: str = "cloud"

    @property
    def skip_claude(self) -> bool:
        """True when the main is Codex and [agents] claude is not set."""
        return self.main_agent == "codex" and self.claude_path is None

    @property
    def skip_codex(self) -> bool:
        """True when the main is Claude and [agents] codex is not set."""
        return self.main_agent == "claude" and self.codex_path is None


def _absolute_path(value: object) -> Path:
    if not isinstance(value, str) or not value:
        raise ConfigError("Expected an absolute path")
    try:
        path = Path(value).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError("Cannot expand path") from exc
    if not path.is_absolute():
        raise ConfigError("Path must be absolute")
    return path


def rota_home(env: Mapping[str, str] | None = None) -> Path:
    """Return the base directory for all runtime data."""
    source = os.environ if env is None else env
    return _absolute_path(source.get("ROTA_HOME") or "~/.rota")


def state_db_path(home: Path) -> Path:
    """Return the path of the database shared by all targets."""
    return home / "state.db"


def config_path(home: Path) -> Path:
    """Return the path of the TOML configuration file."""
    return home / "config"


def validate_target_name(name: str) -> None:
    """Raise TargetNameError if the name is reserved or escapes ROTA_HOME."""
    if not isinstance(name, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]*", name
    ):
        raise TargetNameError("Invalid target name")
    if name.casefold() in RESERVED_TARGET_NAMES:
        raise TargetNameError("Reserved target name")


def validate_task_id(value: object) -> None:
    """Raise ConfigError if the task id is unsafe for filenames or branches."""
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value)
        or ".." in value
        or value.endswith((".", ".lock"))
    ):
        raise ConfigError("Invalid task id")


def target_paths(home: Path, name: str) -> TargetPaths:
    """Compute a target's paths without touching the filesystem."""
    validate_target_name(name)
    root = home / name
    return TargetPaths(
        root=root,
        tasks=root / "tasks",
        results=root / "results",
        reviews=root / "reviews",
        logs=root / "logs",
        worktrees=root / "worktrees",
        todo=root / "TODO.md",
        plans=root / "plans",
    )


def _validate_github(github: object) -> None:
    if not isinstance(github, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", github
    ):
        raise ConfigError("Invalid GitHub repository")


def _check_marker(marker: Path, github: str) -> None:
    try:
        data = tomllib.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TargetNameError("Cannot read target marker") from exc
    existing = data.get("github")
    if not isinstance(existing, str) or existing.casefold() != github.casefold():
        raise TargetNameError("Target marker belongs to another repository")


def ensure_target(home: Path, name: str, github: str) -> TargetPaths:
    """Create a target's directories and marker, or raise on a collision."""
    validate_target_name(name)
    _validate_github(github)
    paths = target_paths(home, name)
    try:
        home.mkdir(parents=True, exist_ok=True)
        for entry in home.iterdir():
            if entry.name != name and entry.name.casefold() == name.casefold():
                raise TargetNameError("Target name differs only by case")
        if paths.root.is_symlink() or (paths.root.exists() and not paths.root.is_dir()):
            raise TargetNameError("Target root must be a directory, not a symlink")
        paths.root.mkdir(exist_ok=True)
        marker = paths.root / MARKER_FILE
        if marker.exists():
            _check_marker(marker, github)
        else:
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=paths.root, delete=False
                ) as stream:
                    temporary = Path(stream.name)
                    stream.write(f'github = "{github}"\n')
                try:
                    os.link(temporary, marker)
                except FileExistsError:
                    temporary.unlink(missing_ok=True)
                    _check_marker(marker, github)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        for directory in (
            paths.tasks,
            paths.results,
            paths.reviews,
            paths.logs,
            paths.worktrees,
        ):
            directory.mkdir(exist_ok=True)
    except (OSError, ValueError) as exc:
        raise ConfigError("Cannot create target directories") from exc
    return paths


def _read_toml(path: Path) -> dict[str, object]:
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigError("Cannot read configuration TOML") from exc


def _table(value: object, allowed: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() - allowed:
        raise ConfigError("Invalid table or unknown configuration key")
    return value


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def load_targets(path: Path) -> dict[str, Target]:
    """Load and validate targets.toml. A missing file means no targets."""
    data = _table(_read_toml(path), {"targets"})
    entries = data.get("targets", {})
    if not isinstance(entries, dict):
        raise ConfigError("targets must be a table")
    targets = {}
    seen = set()
    for name, entry in entries.items():
        validate_target_name(name)
        if name.casefold() in seen:
            raise TargetNameError("Target names differ only by case")
        seen.add(name.casefold())
        targets[name] = _target_from_entry(name, entry)
    return targets


def _target_path_list(value: object, *, field: str, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{field} must be a list")
    for path in value:
        if not _nonempty_string(path):
            raise ConfigError(f"Invalid {label} path")
        plain = path[:-3] if path.endswith("/**") else path
        if (
            path.startswith("/")
            or ".." in path.split("/")
            or "*" in plain
            or "?" in plain
        ):
            raise ConfigError(f"Invalid {label} path")
    return tuple(value)


def _select_path_list(
    value: object, *, field: str, allow_glob: bool = True
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{field} must be a list")
    for path in value:
        if (
            not _nonempty_string(path)
            or path.startswith("/")
            or ".." in path.split("/")
            or "\n" in path
            or "\r" in path
            or "\\" in path
            or (not allow_glob and ("*" in path or "?" in path))
        ):
            raise ConfigError(f"Invalid {field} path")
    return tuple(value)


def _select_config(entry: dict[str, object]) -> SelectConfig | None:
    """Validate the test_select and test_groups tables of a target entry."""
    if "test_groups" not in entry:
        if "test_select" in entry:
            raise ConfigError("test_select requires test_groups")
        return None
    group_entries = entry["test_groups"]
    if not isinstance(group_entries, dict):
        raise ConfigError("test_groups must be a table")
    for name in group_entries:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ConfigError("Invalid test group name")
    groups = []
    for name, value in sorted(group_entries.items()):
        group = _table(value, {"sources", "tests", "command", "also"})
        tests = _select_path_list(group.get("tests", []), field="tests")
        command = group.get("command")
        if not tests or not _nonempty_string(command):
            raise ConfigError("Test groups require tests and a command")
        also = group.get("also", [])
        if not isinstance(also, list) or any(
            not isinstance(other, str) or other not in group_entries or other == name
            for other in also
        ):
            raise ConfigError("Invalid test group also list")
        groups.append(
            SelectGroup(
                name=name,
                sources=_select_path_list(group.get("sources", []), field="sources"),
                tests=tests,
                command=command,
                also=tuple(also),
            )
        )
    settings = _table(
        entry.get("test_select", {}), {"import_roots", "full_paths", "ignore_paths"}
    )
    return SelectConfig(
        groups=tuple(groups),
        import_roots=_select_path_list(
            settings.get("import_roots", []), field="import_roots", allow_glob=False
        ),
        full_paths=_select_path_list(
            settings.get("full_paths", []), field="full_paths"
        ),
        ignore_paths=_select_path_list(
            settings.get("ignore_paths", []), field="ignore_paths"
        ),
    )


def _target_from_entry(name: str, entry: object) -> Target:
    """Validate a target entry using the same rules for loading and registration."""
    required = {
        "path",
        "github",
        "default_branch",
        "setup_command",
        "test_command",
        "lint_command",
    }
    entry = _table(
        entry,
        required
        | {
            "shared_paths",
            "safety_paths",
            "test_select",
            "test_groups",
            "collect_command",
        },
    )
    if not required <= entry.keys() or any(
        not _nonempty_string(entry[key]) for key in required
    ):
        raise ConfigError("Missing or invalid target field")
    if "collect_command" in entry and not _nonempty_string(entry["collect_command"]):
        raise ConfigError("Invalid collect_command")
    target_path = _absolute_path(entry["path"])
    _validate_github(entry["github"])
    shared = _target_path_list(
        entry.get("shared_paths", []), field="shared_paths", label="shared"
    )
    safety = _target_path_list(
        entry.get("safety_paths", []), field="safety_paths", label="safety"
    )
    return Target(
        name=name,
        path=target_path,
        github=entry["github"],
        default_branch=entry["default_branch"],
        setup_command=entry["setup_command"],
        test_command=entry["test_command"],
        lint_command=entry["lint_command"],
        collect_command=entry.get("collect_command"),
        shared_paths=shared,
        safety_paths=safety,
        test_select=_select_config(entry),
    )


def home_relative(path: Path, home: Path) -> str:
    """Return an existing directory under home in the form ~/relative."""
    try:
        resolved_path = path.resolve()
        resolved_home = home.resolve()
        if not resolved_path.is_dir() or resolved_path == resolved_home:
            raise ConfigError("Target path must be a directory below home")
        relative = resolved_path.relative_to(resolved_home)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError("Cannot resolve target path below home") from exc
    return "~/" + relative.as_posix()


def add_target(
    targets_file: Path,
    name: str,
    *,
    path: Path,
    github: str,
    default_branch: str,
    setup_command: str,
    test_command: str,
    lint_command: str,
    shared_paths: Iterable[str] = (),
    home: Path,
    rota_home: Path,
) -> Target:
    """Register a target in targets.toml and create its runtime directories."""
    validate_target_name(name)
    targets = load_targets(targets_file)
    if any(existing.casefold() == name.casefold() for existing in targets):
        raise TargetNameError("Target is already registered")
    stored_path = home_relative(path, home)
    if isinstance(shared_paths, (str, bytes)):
        raise ConfigError("shared_paths must be an iterable of paths")
    entry = {
        "path": stored_path,
        "github": github,
        "default_branch": default_branch,
        "setup_command": setup_command,
        "test_command": test_command,
        "lint_command": lint_command,
        "shared_paths": list(shared_paths),
    }
    target = _target_from_entry(name, entry)
    for value in (
        target.github,
        target.default_branch,
        target.setup_command,
        target.test_command,
        target.lint_command,
        *target.shared_paths,
    ):
        try:
            redacted = redact(value, home=home, rota_home=rota_home)
        except RedactionError as exc:
            raise ConfigError("Target field contains private information") from exc
        if redacted != value:
            raise ConfigError("Target field contains a personal path")
    ensure_target(rota_home, name, github)

    temporary = None
    try:
        try:
            original = targets_file.read_bytes()
        except FileNotFoundError:
            original = b""
        newline = "\r\n" if b"\r\n" in original else "\n"
        prefix = original.decode("utf-8")
        if prefix and not prefix.endswith("\n"):
            prefix += newline
        lines = [f'[targets."{name}"]']
        lines.extend(
            f"{key} = {json.dumps(value, ensure_ascii=False)}"
            for key, value in entry.items()
        )
        text = prefix + newline.join(lines) + newline
        try:
            tomllib.loads(text)
        except ValueError as exc:
            raise ConfigError("Cannot serialize target configuration") from exc
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=targets_file.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text.encode("utf-8"))
        os.replace(temporary, targets_file)
    except (OSError, UnicodeError) as exc:
        raise ConfigError("Cannot write targets file") from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                raise ConfigError("Cannot remove temporary targets file") from exc
    return target


def _workspace_config(value: object, home: Path) -> WorkspaceConfig:
    """Validate the [workspace] table (technical design 4.15)."""
    table = _table(
        value, {"address", "host", "port", "cert_file", "key_file", "allow_list"}
    )
    for key in ("address", "host", "cert_file", "key_file"):
        if key not in table:
            raise ConfigError(f"[workspace] {key} is required")
    address = table["address"]
    try:
        if not isinstance(address, str):
            raise ValueError
        ip = ipaddress.ip_address(address)
        if getattr(ip, "scope_id", None) is not None or not any(
            ip in network for network in _TAILSCALE_NETWORKS
        ):
            raise ValueError
    except ValueError:
        raise ConfigError("[workspace] address must be a Tailscale address") from None
    host = table["host"]
    labels = host.split(".") if isinstance(host, str) else []
    if (
        not isinstance(host, str)
        or not host.isascii()
        or len(host) > 253
        or len(labels) < 2
        or any(_HOST_LABEL.fullmatch(label) is None for label in labels)
    ):
        raise ConfigError("[workspace] host must be a lowercase MagicDNS name")
    port = table.get("port", WORKSPACE_DEFAULT_PORT)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError("[workspace] port must be an integer from 1 to 65535")
    paths: dict[str, Path] = {}
    for key in ("cert_file", "key_file"):
        try:
            paths[key] = _absolute_path(table[key])
        except ConfigError:
            raise ConfigError(f"[workspace] {key} must be an absolute path") from None
    if "allow_list" in table:
        try:
            allow_list = _absolute_path(table["allow_list"])
        except ConfigError:
            raise ConfigError(
                "[workspace] allow_list must be an absolute path"
            ) from None
    else:
        allow_list = home / "workspace" / "devices.json"
    return WorkspaceConfig(
        address=str(ip),
        host=host,
        port=port,
        cert_file=paths["cert_file"],
        key_file=paths["key_file"],
        allow_list=allow_list,
    )


def _positive_integer(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ConfigError("Expected a positive integer")
    return value


def load_config(home: Path) -> Config:
    """Load and validate the configuration file. A missing file means defaults."""
    data = _table(
        _read_toml(config_path(home)),
        {
            "terminal_backend",
            "retention_days",
            "reservation_ttl_min",
            "limits",
            "notify",
            "agents",
            "usage_limit_patterns",
            "doctor",
            "gate",
            "selfcheck",
            "upgrade",
            "main",
            "merge",
            "workspace",
        },
    )
    main = _table(data.get("main", {}), {"agent"})
    main_agent = main.get("agent", "claude")
    if not isinstance(main_agent, str) or main_agent not in ("claude", "codex"):
        raise MainAgentInvalidError('[main] agent는 "claude" 또는 "codex"여야 합니다.')
    merge = _table(data.get("merge", {}), {"mode"})
    merge_mode = merge.get("mode", "cloud")
    if not isinstance(merge_mode, str) or merge_mode not in MERGE_MODES:
        raise ConfigError('[merge] mode는 "cloud" 또는 "user"여야 합니다.')
    backend = data.get("terminal_backend", "tmux")
    if backend != "tmux":
        raise ConfigError("Unsupported terminal backend")
    limits_data = _table(data.get("limits", {}), {"total", "lane_b", "lane_a"})
    total = _positive_integer(limits_data.get("total", 3))
    lane_b = _positive_integer(limits_data.get("lane_b", min(3, total)))
    if lane_b > total:
        raise ConfigError("lane_b exceeds total")
    limits = Limits(
        total=total,
        lane_b=lane_b,
        lane_a=_positive_integer(limits_data.get("lane_a", 2)),
    )
    # Phone notifications are retired; only an inert table still loads (ADR 0051).
    notify = _table(data.get("notify", {}), {"method", "topic"})
    if "topic" in notify or notify.get("method", "none") != "none":
        raise ConfigError("Remove the [notify] table: phone notifications were retired")
    agents = _table(data.get("agents", {}), {"codex", "claude", "mise"})
    agent_paths = {key: _absolute_path(value) for key, value in agents.items()}
    doctor = _table(
        data.get("doctor", {}), {"disk_warn_gb", "disk_fail_gb", "tailscale"}
    )
    disk_warn_gb = _positive_integer(doctor.get("disk_warn_gb", 10))
    disk_fail_gb = _positive_integer(doctor.get("disk_fail_gb", 2))
    if disk_fail_gb > disk_warn_gb:
        raise ConfigError("disk_fail_gb exceeds disk_warn_gb")
    tailscale_path = (
        _absolute_path(doctor["tailscale"]) if "tailscale" in doctor else None
    )
    gate = _table(data.get("gate", {}), {"timeout_min"})
    gate_timeout_min = _positive_integer(
        gate.get("timeout_min", GATE_TIMEOUT_DEFAULT_MIN)
    )
    if gate_timeout_min > GATE_TIMEOUT_MAX_MIN:
        raise ConfigError("gate timeout_min exceeds maximum")
    selfcheck = _table(data.get("selfcheck", {}), {"min_age_days", "hold"})
    selfcheck_min_age_days = _positive_integer(
        selfcheck.get("min_age_days", SELFCHECK_MIN_AGE_DEFAULT_DAYS)
    )
    if selfcheck_min_age_days > SELFCHECK_MIN_AGE_MAX_DAYS:
        raise ConfigError("selfcheck min_age_days exceeds maximum")
    selfcheck_hold = selfcheck.get("hold", [])
    if not isinstance(selfcheck_hold, list) or any(
        not isinstance(item, str)
        or not re.fullmatch(r"(claude|codex)@[0-9]+\.[0-9]+\.[0-9]+", item)
        for item in selfcheck_hold
    ):
        raise ConfigError("Invalid selfcheck hold list")
    upgrade = _table(data.get("upgrade", {}), {"auto"})
    upgrade_auto = upgrade.get("auto", True)
    if not isinstance(upgrade_auto, bool):
        raise ConfigError("upgrade auto must be a boolean")
    patterns_data = _table(data.get("usage_limit_patterns", {}), {"codex", "claude"})
    defaults = (
        "usage limit",
        "rate limit",
        "hit your .*limit",
        "limit reached",
        "quota",
        "out of credits",
    )
    patterns = {"codex": defaults, "claude": defaults}
    for provider, values in patterns_data.items():
        if not isinstance(values, list) or not values:
            raise ConfigError("Usage patterns must be a nonempty list")
        for pattern in values:
            if not _nonempty_string(pattern):
                raise ConfigError("Usage patterns must be nonempty strings")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ConfigError("Invalid usage pattern") from exc
        patterns[provider] = tuple(values)
    # Every table named here was checked by _table above.
    obsolete_config_keys = tuple(
        dotted
        for dotted in OBSOLETE_CONFIG_KEYS
        for table, key in (dotted.split("."),)
        if key in data.get(table, {})
    )
    return Config(
        terminal_backend=backend,
        retention_days=_positive_integer(data.get("retention_days", 30)),
        reservation_ttl_min=_positive_integer(data.get("reservation_ttl_min", 10)),
        limits=limits,
        notify_config_obsolete="notify" in data,
        obsolete_config_keys=obsolete_config_keys,
        codex_path=agent_paths.get("codex"),
        claude_path=agent_paths.get("claude"),
        mise_path=agent_paths.get("mise"),
        usage_limit_patterns=patterns,
        disk_warn_gb=disk_warn_gb,
        disk_fail_gb=disk_fail_gb,
        tailscale_path=tailscale_path,
        gate_timeout_min=gate_timeout_min,
        selfcheck_min_age_days=selfcheck_min_age_days,
        selfcheck_hold=tuple(selfcheck_hold),
        upgrade_auto=upgrade_auto,
        workspace=(
            _workspace_config(data["workspace"], home) if "workspace" in data else None
        ),
        main_agent=main_agent,
        merge_mode=merge_mode,
    )
