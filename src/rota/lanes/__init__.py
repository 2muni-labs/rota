"""Lane adapters: how to start each sub-agent CLI and read its usage limit errors."""

from collections.abc import Mapping
from pathlib import Path

from rota.config import Config, Target
from rota.lanes import base, claude, codex
from rota.lanes.base import LaneCommand, LaneError
from rota.models import Lane
from rota.taskfile import TaskSpec


def build_command(
    *,
    spec: TaskSpec,
    spec_text: str,
    worktree: Path,
    target: Target,
    config: Config,
    environ: Mapping[str, str],
    log_label: str,
    codex_sandbox: codex.CodexSandbox | None = None,
) -> LaneCommand:
    """Build the command of the spec's lane. Lanes other than B and C are refused."""
    if spec.lane is Lane.B:
        if codex_sandbox is None:
            raise LaneError("Lane B requires a Codex sandbox")
        return codex.build_command(
            spec=spec,
            spec_text=spec_text,
            worktree=worktree,
            config=config,
            environ=environ,
            log_label=log_label,
            run_sandbox=codex_sandbox,
        )
    if spec.lane is Lane.C:
        return claude.build_command(
            spec=spec,
            spec_text=spec_text,
            worktree=worktree,
            target=target,
            config=config,
            environ=environ,
            log_label=log_label,
        )
    raise LaneError(f"Unsupported lane: {spec.lane}")


def hit_usage_limit(
    lane: Lane,
    log_path: Path,
    *,
    spec_text: str,
    config: Config,
    environ: Mapping[str, str],
) -> bool:
    """Judge a run that left no valid result. Lanes other than B and C are refused."""
    if lane is Lane.B:
        return codex.hit_usage_limit(
            log_path,
            patterns=base.patterns_for(config, codex.PROVIDER),
            environ=environ,
        )
    if lane is Lane.C:
        return claude.hit_usage_limit(
            log_path,
            spec_text=spec_text,
            patterns=base.patterns_for(config, claude.PROVIDER),
        )
    raise LaneError(f"Unsupported lane: {lane}")
