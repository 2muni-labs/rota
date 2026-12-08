"""m-agent-model-use: the recorded Codex model and the models in rota versions.

ADR 0032. The CLI cases (prepare, review, explore, versions) are in
tests/cli/test_cli.py; these cover the helpers and parse_task.
"""

from pathlib import Path

import pytest

from rota import versions
from rota.taskfile import Effort, TaskFileError, parse_task

REPO = Path(__file__).resolve().parents[2]
DEFAULT = "gpt-6.1-sol"
RESOLVED = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
}


def make_hub(root: Path) -> Path:
    hub = root / "hub"
    (hub / "config").mkdir(parents=True)
    (hub / "config" / "pins.toml").write_bytes(
        (REPO / "config" / "pins.toml").read_bytes()
    )
    return hub


def entry(version: str, **extra: object) -> dict[str, object]:
    return {
        "version": version,
        "sha256": "a" * 64,
        "path": f"/x/{version}",
        "at": "2026-11-26T00:00:00+00:00",
        "source": "apply",
        **extra,
    }


# recorded_model


# parse_task: any well-formed Codex model; prepare compares it with the record


SPEC = """+++
id = "t-model"
title = "Model"
target = "rota"
grade = "{grade}"
lane = "{lane}"
model = "{model}"
effort = "{effort}"
timeout_min = 30
modify = ["src/rota/x.py"]
read = ["src/rota/**"]
verify = ".venv/bin/python -m pytest tests/core"
depends_on = []
+++

# Purpose
"""


@pytest.mark.parametrize(
    "model", ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-7", "o9"]
)
@pytest.mark.parametrize("lane", ["B", "D"])
def test_codex_specs_take_any_well_formed_model(model: str, lane: str) -> None:
    spec = parse_task(SPEC.format(grade="L2", lane=lane, model=model, effort="medium"))
    assert (spec.model, spec.effort) == (model, Effort.MEDIUM)


@pytest.mark.parametrize(
    ("grade", "effort"),
    [("L1", "medium"), ("L2", "low"), ("L3", "medium"), ("L3R", "high")],
)
def test_the_codex_effort_still_follows_the_grade(grade: str, effort: str) -> None:
    with pytest.raises(TaskFileError):
        parse_task(
            SPEC.format(grade=grade, lane="B", model="gpt-6.2-sol", effort=effort)
        )


@pytest.mark.parametrize("model", ["sonnet", "opus", "haiku", "GPT-6", "gpt 6", ".x"])
def test_claude_aliases_and_malformed_names_are_not_codex_models(model: str) -> None:
    with pytest.raises(TaskFileError):
        parse_task(SPEC.format(grade="L2", lane="B", model=model, effort="medium"))


# versions: models


def claude_report(state: dict[str, object] | None) -> dict[str, object]:
    return versions.agent_report(
        "claude",
        installed="2.1.330",
        baseline="2.1.319",
        blocking=("FL-M3",),
        warn=(),
        state=state,
        record=None,
    )


def test_the_claude_models_are_the_resolved_aliases() -> None:
    state = {"current": entry("2.1.330", models=dict(RESOLVED))}
    result = claude_report(state)
    assert result["models"] == RESOLVED
    assert list(result).index("models") == list(result).index("candidate") + 1


@pytest.mark.parametrize("state", [None, {"current": entry("2.1.330")}])
def test_claude_models_are_null_without_a_record(
    state: dict[str, object] | None,
) -> None:
    assert claude_report(state)["models"] is None
