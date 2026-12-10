"""rota relay serve and the shared status body (m-relay-core, ADR 0057)."""
# ruff: noqa: F811 - fixtures imported from test_cli are used as parameters

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rota import config, relay, store
from rota.models import TaskState
from test_cli import (  # noqa: F401
    TARGET,
    USAGE,
    Call,
    Env,
    add_args,
    assert_error,
    env,
    insert,
    repo,
    rota,
)


def without_elapsed(data: dict[str, object]) -> dict[str, object]:
    copy = json.loads(json.dumps(data))
    for row in copy["tasks"]:
        row.pop("elapsed_sec")
    return copy


def test_rota_status_without_a_target_equals_the_relay_body(
    rota: Call, env: Env
) -> None:
    insert(env, "a", TaskState.PREPARED)
    insert(env, "b", TaskState.PREPARED, target="other")
    code, data = rota("status")
    assert code == 0, data
    with closing(relay.open_readonly(config.state_db_path(env.rota_home))) as conn:
        body = relay.status_body(conn, now=datetime.now(UTC))
    expected = json.loads(json.dumps(relay.wrap("status", body)))
    assert without_elapsed(data) == without_elapsed(expected)
    assert [row["id"] for row in data["tasks"]] == ["a", "b"]  # type: ignore[index]


def test_rota_status_with_a_target_still_filters(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert(env, "a", TaskState.PREPARED)
    insert(env, "b", TaskState.PREPARED, target="other")
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = rota("status")
    assert code == 0, data
    assert [row["id"] for row in data["tasks"]] == ["a"]  # type: ignore[index]


class Captured:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []


def fake_run(captured: Captured):  # type: ignore[no-untyped-def]
    async def run(
        directory: Path,
        server: relay.RelayServer,
        watcher: relay.Watcher,
        **kwargs: object,
    ) -> None:
        messages = watcher.prime()
        captured.calls.append(
            {
                "directory": directory,
                "server": server,
                "messages": messages,
                "kwargs": kwargs,
            }
        )

    return run


def test_relay_serve_wires_the_relay(
    rota: Call, env: Env, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert rota(*add_args(repo))[0] == 0
    insert(env, "a", TaskState.PREPARED)
    insert(env, "b", TaskState.PREPARED, target="other")
    monkeypatch.setenv("ROTA_TARGET", TARGET)  # the relay still serves every target
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    code, data = rota("relay", "serve", unchecked=True)
    assert (code, data) == (0, {"ok": True})
    [call] = captured.calls
    directory = relay.relay_dir(env.rota_home)
    assert call["directory"] == directory
    assert directory.is_dir()
    generation = int((directory / relay.GENERATION_FILE).read_text())
    assert generation >= int(datetime.now(UTC).timestamp()) - 60
    kinds = [(m["kind"], m.get("key")) for m in call["messages"]]  # type: ignore[union-attr]
    assert kinds[:3] == [
        ("status", None),
        ("doctor_checks", None),
        ("show", f"{TARGET}/a"),
    ]
    assert ("roadmap", TARGET) in kinds
    assert kinds[-1] == ("versions", None)
    roadmap_data = [
        m["data"]
        for m in call["messages"]
        if m["kind"] == "roadmap"  # type: ignore[union-attr]
    ][0]
    assert roadmap_data["schema_version"] == 1
    assert roadmap_data["ok"] is False and roadmap_data["error"] == "no_roadmap"


def test_relay_serve_needs_a_new_generation_each_start(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    directory = relay.relay_dir(env.rota_home)
    directory.mkdir(mode=0o700)
    (directory / relay.GENERATION_FILE).write_text("99999999999")
    assert rota("relay", "serve", unchecked=True)[0] == 0
    assert int((directory / relay.GENERATION_FILE).read_text()) == 100000000000


def test_relay_serve_refuses_a_bad_relay_directory(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    relay.relay_dir(env.rota_home).write_text("not a directory")
    assert_error(rota("relay", "serve", unchecked=True), 64, "refused")
    assert captured.calls == []


def test_relay_serve_refuses_another_schema(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = config.state_db_path(env.rota_home)
    with closing(store.connect(path)):
        pass
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {len(store.MIGRATIONS) + 1}")
    conn.close()
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    assert_error(rota("relay", "serve", unchecked=True), 64, "refused")
    assert captured.calls == []


def test_relay_serve_needs_the_hub(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ROTA_HUB")
    captured = Captured()
    monkeypatch.setattr(relay, "run", fake_run(captured))
    code, data = rota("relay", "serve", unchecked=True)
    assert (code, data["ok"], data["error"]) == (USAGE, False, "usage")
    assert "ROTA_HUB" in str(data["message"])
    assert captured.calls == []


def test_relay_serve_is_not_a_contract_command(
    rota: Call, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(store.connect(config.state_db_path(env.rota_home))):
        pass
    monkeypatch.setattr(relay, "run", fake_run(Captured()))
    assert rota("relay", "serve", unchecked=True) == (0, {"ok": True})
