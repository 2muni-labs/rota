"""rota daily on the command line (technical design 5.6, m-daily-launchd)."""
# ruff: noqa: F811 - fixtures imported from test_cli are used as parameters

from datetime import UTC, datetime
from pathlib import Path

import pytest

from rota import bg, config, notify, store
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

    monkeypatch.setattr(bg, "deliver_idle", fake)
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


# rota daily --report (m-daily-report-notify)

REPORT_DATE = "2026-12-08"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch, env: Env) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def fake(event: str, **kwargs: object) -> notify.Outcome:
        calls.append({"event": event, **kwargs})
        return notify.Outcome.SENT

    monkeypatch.setattr(notify, "send", fake)
    monkeypatch.setenv("ROTA_TARGET", "sample")
    return calls


def report_path(env: Env, target: str = "sample", date: str = REPORT_DATE) -> Path:
    return config.target_paths(env.rota_home, target).root / "reports" / f"{date}.md"


def test_rota_daily_report_sends_daily_report(
    rota: Call, env: Env, sent: list[dict[str, object]]
) -> None:
    write(report_path(env), "# 일일 보고\n")
    code, data = rota("daily", "--report", REPORT_DATE, unchecked=True)
    assert code == 0, data
    assert data == {
        "ok": True,
        "target": "sample",
        "date": REPORT_DATE,
        "notified": "sent",
    }
    [call] = sent
    assert call["event"] == "daily_report"
    assert (call["target"], call["task_id"]) == ("sample", REPORT_DATE)
    assert call.get("dedup", True) is True


@pytest.mark.parametrize(
    "outcome",
    [notify.Outcome.DISABLED, notify.Outcome.FAILED, notify.Outcome.SUPPRESSED],
)
def test_the_notification_result_never_fails_the_command(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    sent: list[dict[str, object]],
    outcome: notify.Outcome,
) -> None:
    monkeypatch.setattr(notify, "send", lambda event, **kwargs: outcome)
    write(report_path(env), "# 일일 보고\n")
    code, data = rota("daily", "--report", REPORT_DATE, unchecked=True)
    assert code == 0, data
    assert data["notified"] == outcome.value


def test_a_missing_report_is_refused_without_a_notification(
    rota: Call, env: Env, sent: list[dict[str, object]]
) -> None:
    assert_error(
        rota("daily", "--report", REPORT_DATE, unchecked=True), 64, "report_missing"
    )
    assert sent == []


def test_an_empty_report_is_refused(
    rota: Call, env: Env, sent: list[dict[str, object]]
) -> None:
    write(report_path(env), "")
    assert_error(
        rota("daily", "--report", REPORT_DATE, unchecked=True), 64, "report_missing"
    )
    assert sent == []


def test_a_report_of_another_target_does_not_count(
    rota: Call, env: Env, sent: list[dict[str, object]]
) -> None:
    write(report_path(env, target="other"), "# 일일 보고\n")
    assert_error(
        rota("daily", "--report", REPORT_DATE, unchecked=True), 64, "report_missing"
    )
    assert sent == []


def test_a_symlinked_report_is_refused(
    rota: Call, env: Env, tmp_path: Path, sent: list[dict[str, object]]
) -> None:
    real = tmp_path / "elsewhere.md"
    real.write_text("# 일일 보고\n", encoding="utf-8")
    path = report_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(real)
    assert_error(
        rota("daily", "--report", REPORT_DATE, unchecked=True), 64, "report_missing"
    )
    assert sent == []


def test_a_directory_is_not_a_report(
    rota: Call, env: Env, sent: list[dict[str, object]]
) -> None:
    report_path(env).mkdir(parents=True)
    assert_error(
        rota("daily", "--report", REPORT_DATE, unchecked=True), 64, "report_missing"
    )
    assert sent == []


@pytest.mark.parametrize(
    "date", ["2026-12-32", "2026-2-08", "20261208", "2026-12-08x", "../x", ""]
)
def test_an_invalid_date_is_refused(
    rota: Call, env: Env, sent: list[dict[str, object]], date: str
) -> None:
    assert_error(rota("daily", "--report", date, unchecked=True), 64, "invalid_date")
    assert sent == []


@pytest.mark.parametrize("value", [None, "", "../x", "Bad Name"])
def test_the_report_needs_a_valid_target(
    rota: Call,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    sent: list[dict[str, object]],
    value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv("ROTA_TARGET", raising=False)
    else:
        monkeypatch.setenv("ROTA_TARGET", value)
    assert_error(rota("daily", "--report", REPORT_DATE, unchecked=True), 64, "usage")
    assert sent == []


def test_rota_daily_without_report_still_queues(
    rota: Call, env: Env, daily: list[str], sent: list[dict[str, object]]
) -> None:
    write_targets(env)
    set_main(env, "codex")
    code, data = rota("daily", unchecked=True)
    assert code == 0, data
    assert set(data) == {"ok", "date", "main_agent", "queued", "existing"}
    assert sent == []
