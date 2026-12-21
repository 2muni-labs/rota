"""Lane B: codex exec, and its structured usage limit errors."""

import socket
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from rota.config import Config
from rota.lanes.base import (
    LaneCommand,
)
from rota.taskfile import TaskSpec

PROVIDER = "codex"
# Turn off the user's hooks and plugin MCP servers (measured on codex-cli 0.160.0).
ISOLATION_ARGS: tuple[str, ...] = ("--disable", "hooks", "--disable", "plugins")
FAKE_PROXY_ENV = "ROTA_FAKE_PROXY"
FAKE_PROXY_PORT = 9
FAKE_READY_ENV = "ROTA_FAKE_READY"
FAKE_DENIED_REQUEST = b"CONNECT denied.invalid:443 HTTP/1.1\r\n\r\n"


@dataclass(frozen=True, slots=True, kw_only=True)
class CodexSandbox:
    """The per-run proxy port and TMPDIR of a sandboxed Codex run."""

    port: int
    tmpdir: Path


def codex_home(environ: Mapping[str, str]) -> Path:
    """Return HOME/.codex; CODEX_HOME may only name the same directory."""
    raise NotImplementedError


def build_command(
    *,
    spec: TaskSpec,
    spec_text: str,
    worktree: Path,
    config: Config,
    environ: Mapping[str, str],
    log_label: str,
    run_sandbox: CodexSandbox,
) -> LaneCommand:
    """Build codex exec under the rota Codex profile, behind the proxy."""
    raise NotImplementedError


def command_events(log_text: str) -> int:
    """Count item.completed events of command_execution items in a log."""
    raise NotImplementedError


def fake_proxy_listener(
    environ: Mapping[str, str],
) -> Callable[[], socket.socket] | None:
    """In fake agent mode, a proxy listener factory that never binds."""
    raise NotImplementedError


def build_review_command(
    *,
    worktree: Path,
    prompt: str,
    output_path: Path,
    model: str,
    effort: str,
    config: Config,
    environ: Mapping[str, str],
    run_sandbox: CodexSandbox,
) -> LaneCommand:
    """codex exec under the review-mode rota profile, behind the proxy."""
    raise NotImplementedError


def thread_id_from_log(log_text: str) -> str | None:
    """Return the thread id of the first valid thread.started event."""
    raise NotImplementedError


def structured_limit(log_text: str, codex_home: Path) -> bool | None:
    """Read the rollout's last turn error. None means the file cannot tell."""
    raise NotImplementedError


def hit_usage_limit(
    log_path: Path, *, patterns: Iterable[str], environ: Mapping[str, str]
) -> bool:
    """Judge by the structured error, falling back to error messages in the log."""
    raise NotImplementedError
