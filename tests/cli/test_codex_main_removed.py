"""The Codex main is gone (ADR 0052, technical design 5.6)."""

import dataclasses
import importlib.util
import inspect
import json

import pytest

from rota import (
    config,
    guard,
    hooks,
    latest,
    launcher,
    scheduler,
    service,
    store,
    upgrade,
    versions,
    waiter,
)
from rota.cli import main

GONE = {
    launcher: (
        "CODEX_HOME_NAME",
        "CODEX_PROFILE",
        "CODEX_EFFORT",
        "MAIN_HOOKS_PAUSE",
        "MAIN_HOOKS_WARNING",
        "SESSION_START_TIMEOUT_SEC",
        "main_hooks_pause",
        "wait_for_session_start",
        "CODEX_HOOKS",
        "CODEX_RULES",
        "InstructionsTooLargeError",
        "CodexHomeUnsafeError",
        "write_codex_home",
        "build_codex_plan",
    ),
    store: (
        "Notice",
        "insert_notice",
        "pending_notices",
        "claim_notices",
        "release_notices",
        "insert_daily_notice",
        "idle_stop_wait",
        "wait_ended",
    ),
    hooks: ("handle_codex_stop",),
    guard: (
        "APPROVAL_PREFIX",
        "patch_paths",
        "handle_patch",
        "_PATCH_FAILURE_OUTPUT",
        "_is_at_or_under",
    ),
    upgrade: ("IDLE_NOTES",),
    scheduler: ("LaneUnavailableError",),
}


@pytest.mark.parametrize(
    ("module", "name"),
    [(module, name) for module, names in GONE.items() for name in names],
    ids=lambda value: getattr(value, "__name__", value),
)
def test_the_codex_main_names_are_gone(module: object, name: str) -> None:
    assert not hasattr(module, name)


def test_the_bg_module_is_gone() -> None:
    assert importlib.util.find_spec("rota.bg") is None


def test_no_daily_launchd_agent() -> None:
    assert "rota.daily" not in service.LABELS


def test_the_upgrade_env_has_no_main_agent() -> None:
    names = {item.name for item in dataclasses.fields(upgrade.UpgradeEnv)}
    assert "main_agent" not in names


@pytest.mark.parametrize(
    ("function", "parameter"),
    [
        (hooks.run_hook, "agent"),
        (guard.handle, "agent"),
        (waiter.wait_for_merge, "merge_mode"),
        (waiter.wait_for_pull_request, "merge_mode"),
        (scheduler.dispatch, "skip_claude"),
        (versions.build_report, "skip_claude"),
        (latest.load_urls, "skip_claude"),
        (latest.refresh, "skip_claude"),
        (latest.check, "skip_claude"),
    ],
    ids=lambda value: getattr(value, "__name__", value),
)
def test_the_codex_main_parameters_are_gone(function: object, parameter: str) -> None:
    assert parameter not in inspect.signature(function).parameters  # type: ignore[arg-type]


def test_the_config_has_no_main_agent_or_merge_mode() -> None:
    names = {item.name for item in dataclasses.fields(config.Config)}
    assert names.isdisjoint({"main_agent", "merge_mode"})
    assert not hasattr(config.Config, "skip_claude")


@pytest.mark.parametrize(
    "argv",
    [
        ["hook", "pre-patch"],
        ["hook", "stop", "--agent", "codex"],
        ["hook", "pre-bash", "--agent", "claude"],
    ],
)
def test_the_codex_hooks_are_usage_errors(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 64
    assert json.loads(capsys.readouterr().out)["error"] == "usage"
