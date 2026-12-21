"""Prepare, check and switch Codex in the rota mise (ADR 0019, FL-M7)."""

import fcntl
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import tomllib
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from rota import proxy, sandbox
from rota.config import Config
from rota.lanes.codex import ISOLATION_ARGS
from rota.selfcheck import (
    CODESIGN,
    GIT,
    SESSION_PATH,
    CheckResult,
    Command,
    CurrentCheck,
    Fetch,
    FetchError,
    SelfcheckError,
    SwitchReport,
    _link_state,
    _restore_link,
    _switch_link,
    agents_state_path,
    http_get,
    load_agents_state,
    parse_version,
    run_command,
    run_session,
    save_agents_state,
    sha256_file,
)

RELEASES_URL = (
    "https://api.github.com/repos/openai/codex/releases?per_page=10&page={page}"
)
RELEASE_PAGES = 3
RELEASES_LIMIT = 32 << 20
SUMS_URL = (
    "https://github.com/openai/codex/releases/download/"
    "rust-v{version}/codex-package_SHA256SUMS"
)
SUMS_LIMIT = 64 << 10
MISE_TIMEOUT_SEC = 120
MISE_INSTALL_TIMEOUT_SEC = 900
ISOLATION_TIMEOUT_SEC = 180
ISOLATION_PROMPT = "Reply with the single word ok."
MODELS_TIMEOUT_SEC = 60
REQUIRED_EFFORTS = ("low", "medium", "high", "xhigh")
MACHO_MAGICS = frozenset(
    {
        b"\xcf\xfa\xed\xfe",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xfe\xed\xfa\xce",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xca\xfe\xba\xbf",
    }
)
CODEX_AUTOMATED_IDS = frozenset({"FL-M4", "S-M2", "S-M2b", "isolation"})
SANDBOX_TIMEOUT_SEC = 300
SANDBOX_PROBE_HOST = "example.com"
SANDBOX_PROBE_FILE = "probe.txt"
PREVIOUS_DIR = "previous"
MISE_FILES = ("config.toml", "mise.lock")

Mise = Callable[
    [Sequence[str], Path, Mapping[str, str], float], subprocess.CompletedProcess[str]
]
Run = Callable[
    [Sequence[str], Path, Mapping[str, str], float, str],
    subprocess.CompletedProcess[str],
]


def run_with_input(
    argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float, text: str
) -> subprocess.CompletedProcess[str]:
    raise NotImplementedError


# Models (ADR 0032)


def select_model(stdout: str) -> str | None:
    raise NotImplementedError


def list_model(binary: Path, command: Command) -> str | None:
    raise NotImplementedError


def current_model(
    entry: Mapping[str, object] | None, pins: CodexPins
) -> tuple[str, str]:
    raise NotImplementedError


def recorded_model(hub: Path, rota_home: Path) -> tuple[str, str]:
    """Return the current recorded Codex model, falling back to the pins."""
    raise NotImplementedError


# Pins and layout


@dataclass(frozen=True)
class CodexPins:
    sha256: str
    version: str
    codesign_team: str
    blocking: tuple[str, ...]
    warn: tuple[str, ...]
    default_model: str = ""


def load_codex_pins(hub: Path) -> CodexPins:
    raise NotImplementedError


@dataclass(frozen=True)
class CodexPlatform:
    lock_key: str
    asset: str


def codex_platform(machine: str) -> CodexPlatform:
    raise NotImplementedError


@dataclass(frozen=True)
class CodexLayout:
    root: Path
    candidate: Path
    data: Path
    cache: Path
    state: Path
    installs: Path
    link: Path


def codex_layout(rota_home: Path) -> CodexLayout:
    raise NotImplementedError


def mise_env(
    layout: CodexLayout, config_dir: Path, home: Path, environ: Mapping[str, str]
) -> dict[str, str]:
    raise NotImplementedError


def config_text(version: str) -> str:
    raise NotImplementedError


# Preparing a version and the FL-M4 checks


@dataclass(frozen=True)
class Prepared:
    version: str
    binary: Path
    sha256: str


def prepare_version(
    version: str,
    *,
    layout: CodexLayout,
    pins: CodexPins,
    platform: CodexPlatform,
    mise_path: Path,
    home: Path,
    environ: Mapping[str, str],
    mise: Mise,
    fetch: Fetch,
    command: Command,
) -> Prepared | str:
    raise NotImplementedError


def remove_install(layout: CodexLayout, version: str, protected: set[Path]) -> None:
    raise NotImplementedError


# The isolation check


@dataclass(frozen=True)
class IsolationContext:
    binary: Path
    workdir: Path
    project: Path
    run: Run
    env: Mapping[str, str]
    model: str


def codex_env(home: Path, environ: Mapping[str, str]) -> dict[str, str]:
    raise NotImplementedError


def isolation_argv(
    binary: Path, project: Path, output: Path, *, isolated: bool, model: str
) -> list[str]:
    raise NotImplementedError


def check_isolation(ctx: IsolationContext) -> CheckResult:
    raise NotImplementedError


# The S-M2 and S-M2b checks (ADR 0028): one run under the profile behind the proxy


class ProbeProxy(Protocol):
    def start(self) -> int: ...
    def alive(self) -> bool: ...
    def stop(self) -> None: ...
    def events(self) -> tuple[proxy.ProxyEvent, ...]: ...


ProxyFactory = Callable[[frozenset[str], Path], ProbeProxy]


def default_proxy(hosts: frozenset[str], log_path: Path) -> ProbeProxy:
    raise NotImplementedError


@dataclass(frozen=True)
class SandboxContext:
    binary: Path
    workdir: Path
    project: Path
    home: Path
    hosts: frozenset[str]
    run: Run
    env: Mapping[str, str]
    canary_name: str
    canary_token: str
    write_token: str
    proxy_factory: ProxyFactory
    model: str


def sandbox_probe_argv(binary: Path, project: Path, model: str) -> list[str]:
    raise NotImplementedError


def sandbox_probe_prompt(canary: Path, write_token: str) -> str:
    raise NotImplementedError


def check_sandbox(ctx: SandboxContext) -> tuple[CheckResult, CheckResult]:
    raise NotImplementedError


# Run


@dataclass(frozen=True)
class CodexReport:
    status: str
    reason: str | None
    current: str | None
    latest: str | None
    candidate: str | None
    checks: tuple[CheckResult, ...]
    warnings: tuple[str, ...]
    reused: bool
    model: str | None = None

    def to_json(self) -> dict[str, object]:
        raise NotImplementedError


def run_codex(
    *,
    hub: Path,
    rota_home: Path,
    home: Path,
    settings: Config,
    now: datetime,
    fetch: Fetch = http_get,
    command: Command = run_command,
    mise: Mise = run_session,
    machine: str | None = None,
    environ: Mapping[str, str] | None = None,
    session: Run = run_with_input,
    proxy_factory: ProxyFactory = default_proxy,
) -> CodexReport:
    raise NotImplementedError


# The version in use


# Switch and rollback


def apply_codex(
    *,
    hub: Path,
    rota_home: Path,
    home: Path,
    now: datetime,
    machine: str | None = None,
) -> SwitchReport:
    raise NotImplementedError


def rollback_codex(
    *, rota_home: Path, home: Path, now: datetime, machine: str | None = None
) -> SwitchReport:
    raise NotImplementedError


def check_current_codex(
    *, rota_home: Path, codex_path: Path, command: Command = run_command
) -> CurrentCheck:
    raise NotImplementedError
