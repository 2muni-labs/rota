"""rota daily on the command line (technical design 5.6, m-daily-launchd)."""
# ruff: noqa: F811 - fixtures imported from test_cli are used as parameters

from datetime import UTC, datetime
from pathlib import Path

import pytest

from rota import bg, config, store
from test_cli import (  # noqa: F401
    Call,
    Env,
    assert_error,
    env,
    rota,
    write,
)
from test_cli_upgrade import write_targets

NOW = datetime(2026, 12, 7, 23, 57, tzinfo=UTC)


@pytest.fixture
def daily(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake(target: str, *, rota_home: Path) -> tuple[int, ...]:
        calls.append(target)
        return ()

    monkeypatch.setattr(bg, "deliver", fake)
    monkeypatch.setattr(bg, "_now", lambda: NOW)
    monkeypatch.delenv("ROTA_TARGET", raising=False)
    return calls


def set_main(env: Env, agent: str) -> None:
    write(config.config_path(env.rota_home), f'[main]\nagent = "{agent}"\n')


def test_rota_daily_queues_every_target_for_a_codex_main(
    rota: Call, env: Env, daily: list[str]
) -> None:
    write_targets(env)
    set_main(env, "codex")
    code, data = rota("daily", unchecked=True)
    assert code == 0, data
    assert data == {
        "ok": True,
        "date": "2026-12-08",
        "main_agent": "codex",
        "queued": ["other", "rota"],
        "existing": [],
    }
    assert daily == ["other", "rota"]
    conn = store.connect(config.state_db_path(env.rota_home))
    try:
        texts = [n.text for n in store.pending_notices(conn, target="rota")]
    finally:
        conn.close()
    assert texts == [bg.daily_notice_text("2026-12-08")]


def test_rota_daily_again_reports_the_existing_notices(
    rota: Call, env: Env, daily: list[str]
) -> None:
    write_targets(env)
    set_main(env, "codex")
    rota("daily", unchecked=True)
    code, data = rota("daily", unchecked=True)
    assert code == 0, data
    assert data["queued"] == []
    assert data["existing"] == ["other", "rota"]


def test_rota_daily_for_a_claude_main_queues_nothing(
    rota: Call, env: Env, daily: list[str]
) -> None:
    write_targets(env)
    set_main(env, "claude")
    code, data = rota("daily", unchecked=True)
    assert code == 0, data
    assert data == {
        "ok": True,
        "date": "2026-12-08",
        "main_agent": "claude",
        "queued": [],
        "existing": [],
    }
    assert daily == []
