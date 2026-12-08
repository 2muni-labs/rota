"""The Codex selfcheck and version records are gone (ADR 0052)."""

import importlib.util
import inspect
import json
from pathlib import Path

import pytest

from rota import doctor, latest, launcher, selfcheck, versions
from rota.cli import main

ROOT = Path(__file__).resolve().parents[2]


def test_the_selfcheck_codex_module_is_gone() -> None:
    assert importlib.util.find_spec("rota.selfcheck_codex") is None
    assert not (ROOT / "src" / "rota" / "selfcheck_codex.py").exists()


def test_only_claude_is_an_agent() -> None:
    assert versions.AGENTS == ("claude",)
    assert latest.AGENTS == ("claude",)


def test_doctor_has_no_codex_item() -> None:
    assert "codex_auth" not in doctor.PAUSE_ITEMS
    assert "check_current_codex" not in inspect.signature(doctor.run_doctor).parameters


def test_versions_takes_no_codex_path() -> None:
    assert "codex_path" not in inspect.signature(versions.build_report).parameters


def test_the_versions_contract_is_v2_only() -> None:
    assert not (ROOT / "schemas" / "cli" / "versions.v1.json").exists()
    assert (ROOT / "schemas" / "cli" / "versions.v2.json").exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["selfcheck", "--apply", "codex"],
        ["selfcheck", "--rollback", "codex"],
    ],
)
def test_a_codex_switch_is_a_usage_error(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 64
    assert json.loads(capsys.readouterr().out)["error"] == "usage"


def test_an_old_codex_entry_in_agents_json_still_loads(tmp_path: Path) -> None:
    path = selfcheck.agents_state_path(tmp_path)
    # An older rota wrote a codex entry; it is no longer validated (ADR 0052).
    path.write_text(
        json.dumps({"format": 1, "agents": {"codex": {"current": "not checked"}}}),
        encoding="utf-8",
    )
    state = selfcheck.load_agents_state(path)
    assert state["agents"]["codex"] == {"current": "not checked"}


def test_open_warns_only_about_claude() -> None:
    codex = selfcheck.CurrentCheck("no_record", None, None)
    assert launcher.selfcheck_warnings({"codex": codex}, None) == []
