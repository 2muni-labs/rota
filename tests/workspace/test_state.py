"""Shared workspace state (m-ws-state): canvases, layout rules 1-6, events.

Every reply, event and snapshot is checked against
schemas/workspace/protocol.v1.json.
"""

import copy
import json
import os
import stat
from pathlib import Path

import jsonschema
import pytest

from rota.workspace import state
from rota.workspace.state import (
    EVENT_KEEP,
    MAX_PANELS,
    PANEL_KINDS,
    STATE_FILE,
    SaveError,
    Workspace,
)

CONTRACT = Path(__file__).resolve().parents[2] / "schemas" / "workspace"
SCHEMA = json.loads((CONTRACT / "protocol.v1.json").read_text(encoding="utf-8"))


def validator(definition: str) -> jsonschema.Draft202012Validator:
    s = dict(SCHEMA)
    s.pop("oneOf")
    s["$ref"] = f"#/$defs/{definition}"
    return jsonschema.Draft202012Validator(s)


SERVER = validator("server")
CANVAS = validator("canvas")
LAYOUT_CHANGE = validator("client.layout_change")


def checked(message: dict | None) -> dict | None:
    if message is not None:
        SERVER.validate(message)
    return message


def apply(
    ws: Workspace, message: dict, *, conn_gen: int = 1, can_write: bool = True
) -> tuple[dict, dict | None]:
    reply, event = ws.apply(message, conn_gen=conn_gen, can_write=can_write)
    checked(reply)
    checked(event)
    return reply, event


def change(
    request_id: str, *changes: dict, base: int = 0, target: str = "rota"
) -> dict:
    message = {
        "type": "layout_change",
        "target": target,
        "base_version": base,
        "request_id": request_id,
        "changes": list(changes),
    }
    return message


def add(kind: str = "terminal", target: str = "rota", **where: float) -> dict:
    ref = (
        {"target": target, "instance": "i-1"}
        if kind == "terminal"
        else {"target": target}
    )
    return {
        "op": "add",
        "kind": kind,
        "ref": ref,
        "x": where.get("x", 0),
        "y": where.get("y", 0),
        "w": where.get("w", 640),
        "h": where.get("h", 480),
    }


def op(name: str, panel_id: str, base_rev: int, **fields: float) -> dict:
    return {"op": name, "panel_id": panel_id, "base_rev": base_rev, **fields}


def load(path: Path, **kwargs: object) -> Workspace:
    """Workspace.load with a clock at 0, so stream generations count from 1."""
    kwargs.setdefault("now", lambda: 0.0)
    return Workspace.load(path, **kwargs)  # type: ignore[arg-type]


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "workspace" / STATE_FILE


@pytest.fixture
def ws(path: Path) -> Workspace:
    path.parent.mkdir()
    return load(path)


def saved(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# --- constants ---------------------------------------------------------------


def test_constants() -> None:
    assert state.FORMAT == 1
    assert STATE_FILE == "state.v1.json"
    assert PANEL_KINDS == (
        "terminal",
        "board",
        "log",
        "task",
        "diff",
        "process",
        "merge",
        "ops",
        "agents",
        "progress",
    )
    assert EVENT_KEEP == 1024
    assert MAX_PANELS == 256


def test_the_panel_kinds_fit_the_contract() -> None:
    kind = validator("panel_kind")
    for name in PANEL_KINDS:
        kind.validate(name)


# --- load and the file -------------------------------------------------------


def test_a_missing_file_starts_empty_and_is_written(ws: Workspace, path: Path) -> None:
    assert (ws.stream_gen, ws.seq, ws.input_locked, ws.preserved) == (1, 0, False, None)
    assert saved(path) == {
        "format": 1,
        "stream_gen": 1,
        "next_panel": 1,
        "canvases": {},
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert ws.canvas("rota") == {"version": 0, "panels": {}}


def test_the_file_is_compact_sorted_json(ws: Workspace, path: Path) -> None:
    apply(ws, change("r-1", add()))
    text = path.read_text(encoding="utf-8")
    assert text == json.dumps(saved(path), sort_keys=True, separators=(",", ":"))


def test_a_restart_keeps_the_canvases_and_starts_a_new_stream(
    ws: Workspace, path: Path
) -> None:
    apply(ws, change("r-1", add(), add("log", x=700)))
    before = ws.canvas("rota")
    again = load(path)
    assert again.stream_gen == 2
    assert again.seq == 0
    assert again.canvas("rota") == before
    assert saved(path)["stream_gen"] == 2
    assert saved(path)["next_panel"] == 3
    reply, _ = apply(again, change("r-2", add(), base=1))
    assert reply["added"] == ["p-3"]


def test_the_lock_is_not_saved(ws: Workspace, path: Path) -> None:
    ws.set_input_lock(True)
    assert "input_locked" not in saved(path)
    assert load(path).input_locked is False


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"[]",
        b'{"format": 2, "stream_gen": 1, "next_panel": 1, "canvases": {}}',
        b'{"format": 1, "stream_gen": 0, "next_panel": 1, "canvases": {}}',
        b'{"format": 1, "stream_gen": 1, "next_panel": 0, "canvases": {}}',
        b'{"format": 1, "stream_gen": 1, "next_panel": 1}',
        b'{"format": 1, "stream_gen": true, "next_panel": 1, "canvases": {}}',
        b'{"format": 1, "stream_gen": 1, "next_panel": 1, "canvases": []}',
        b'{"format": 1, "stream_gen": 1, "next_panel": 1, "canvases":'
        b' {"rota": {"version": 1, "panels": {"p-1": {"kind": "terminal"}}}}}',
        b'{"format": 1, "stream_gen": 1, "next_panel": 1, "canvases":'
        b' {"rota": {"version": -1, "panels": {}}}}',
        b"\xff\xfe",
    ],
)
def test_an_unsupported_file_is_kept_aside_and_reported(
    path: Path, content: bytes
) -> None:
    path.parent.mkdir()
    path.write_bytes(content)
    ws = load(path)
    aside = path.with_name(STATE_FILE + ".unsupported")
    assert ws.preserved == aside
    assert aside.read_bytes() == content
    assert ws.stream_gen == 1
    assert ws.canvas("rota") == {"version": 0, "panels": {}}
    assert saved(path)["canvases"] == {}


def test_a_second_unsupported_file_gets_a_numbered_name(path: Path) -> None:
    path.parent.mkdir()
    first = path.with_name(STATE_FILE + ".unsupported")
    first.write_bytes(b"older")
    path.write_bytes(b"newer")
    ws = load(path)
    assert ws.preserved == path.with_name(STATE_FILE + ".unsupported.1")
    assert first.read_bytes() == b"older"
    assert ws.preserved.read_bytes() == b"newer"


def test_a_failed_first_save_is_a_save_error(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.parent.mkdir()

    def fail(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(SaveError):
        load(path)
    assert sorted(p.name for p in path.parent.iterdir()) == []


# --- canvas and snapshot ------------------------------------------------------


def test_canvas_and_snapshot_are_copies(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    canvas = ws.canvas("rota")
    canvas["panels"]["p-1"]["x"] = 999
    canvas["version"] = 99
    snap = ws.snapshot()
    snap["canvases"]["rota"]["panels"].clear()
    assert ws.canvas("rota")["panels"]["p-1"]["x"] == 0
    assert ws.snapshot()["canvases"]["rota"]["version"] == 1


def test_the_snapshot_holds_every_used_canvas(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    apply(ws, change("r-2", add(target="other"), target="other"))
    ws.set_input_lock(True)
    snap = checked(ws.snapshot())
    assert snap == {
        "type": "snapshot",
        "stream_gen": 1,
        "seq": 3,
        "canvases": {"rota": ws.canvas("rota"), "other": ws.canvas("other")},
        "input_locked": True,
    }


def test_an_emptied_canvas_stays_in_the_snapshot(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    apply(ws, change("r-2", op("remove", "p-1", 1), base=1))
    assert ws.snapshot()["canvases"] == {"rota": {"version": 2, "panels": {}}}


# --- applied changes ------------------------------------------------------------


def test_add_assigns_ids_z_and_rev(ws: Workspace, path: Path) -> None:
    reply, event = apply(ws, change("r-1", add(), add("log", x=700, w=320, h=200)))
    assert reply == {
        "type": "layout_result",
        "request_id": "r-1",
        "result": "applied",
        "version": 1,
        "added": ["p-1", "p-2"],
    }
    terminal = {
        "kind": "terminal",
        "ref": {"target": "rota", "instance": "i-1"},
        "x": 0,
        "y": 0,
        "w": 640,
        "h": 480,
        "z": 0,
        "rev": 1,
    }
    log = {
        "kind": "log",
        "ref": {"target": "rota"},
        "x": 700,
        "y": 0,
        "w": 320,
        "h": 200,
        "z": 1,
        "rev": 1,
    }
    assert event == {
        "type": "event",
        "stream_gen": 1,
        "seq": 1,
        "kind": "layout",
        "target": "rota",
        "version": 1,
        "request_id": "r-1",
        "panels": {"p-1": terminal, "p-2": log},
    }
    assert ws.canvas("rota") == {"version": 1, "panels": {"p-1": terminal, "p-2": log}}
    assert saved(path)["canvases"]["rota"] == ws.canvas("rota")
    assert saved(path)["next_panel"] == 3
    assert ws.seq == 1


def test_move_resize_raise_and_remove(ws: Workspace) -> None:
    apply(ws, change("r-1", add(), add(), add()))
    reply, event = apply(
        ws,
        change(
            "r-2",
            op("move", "p-1", 1, x=10, y=20),
            op("resize", "p-2", 1, w=100, h=50),
            op("raise", "p-3", 1),
            base=1,
        ),
    )
    assert reply == {
        "type": "layout_result",
        "request_id": "r-2",
        "result": "applied",
        "version": 2,
    }
    assert event is not None
    panels = ws.canvas("rota")["panels"]
    assert (panels["p-1"]["x"], panels["p-1"]["y"], panels["p-1"]["z"]) == (10, 20, 0)
    assert panels["p-1"]["rev"] == 2
    assert (panels["p-2"]["w"], panels["p-2"]["h"], panels["p-2"]["rev"]) == (
        100,
        50,
        2,
    )
    assert (panels["p-2"]["x"], panels["p-2"]["y"]) == (0, 0)
    assert (panels["p-3"]["z"], panels["p-3"]["rev"]) == (2, 2)  # already on top
    assert event["panels"] == {
        "p-1": panels["p-1"],
        "p-2": panels["p-2"],
        "p-3": panels["p-3"],
    }
    _, event = apply(ws, change("r-3", op("remove", "p-3", 2), base=2))
    assert event is not None
    assert event["panels"] == {"p-3": None}
    assert "p-3" not in ws.canvas("rota")["panels"]


def test_resize_from_the_left_edge_moves_too(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    apply(ws, change("r-2", op("resize", "p-1", 1, x=-40, y=-30, w=680, h=510)))
    panel = ws.canvas("rota")["panels"]["p-1"]
    assert (panel["x"], panel["y"], panel["w"], panel["h"]) == (-40, -30, 680, 510)


def test_raise_of_the_only_panel_keeps_its_z(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    apply(ws, change("r-2", op("raise", "p-1", 1)))
    panel = ws.canvas("rota")["panels"]["p-1"]
    assert (panel["z"], panel["rev"]) == (0, 2)


def test_raise_goes_above_every_other_panel(ws: Workspace) -> None:
    apply(ws, change("r-1", add(), add(), add()))
    apply(ws, change("r-2", op("raise", "p-3", 1)))
    apply(ws, change("r-3", op("raise", "p-3", 2)))
    assert ws.canvas("rota")["panels"]["p-3"]["z"] == 2
    apply(ws, change("r-4", op("raise", "p-1", 1)))
    assert ws.canvas("rota")["panels"]["p-1"]["z"] == 3


def test_ids_are_never_reused(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    apply(ws, change("r-2", op("remove", "p-1", 1)))
    reply, _ = apply(ws, change("r-3", add()))
    assert reply["added"] == ["p-2"]


def test_ids_are_unique_across_targets(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    reply, _ = apply(ws, change("r-2", add(target="other"), target="other"))
    assert reply["added"] == ["p-2"]
    assert ws.canvas("rota")["version"] == 1
    assert ws.canvas("other")["version"] == 1


def test_another_panel_changing_meanwhile_is_no_conflict(ws: Workspace) -> None:
    apply(ws, change("r-1", add(), add()))
    apply(ws, change("r-2", op("move", "p-1", 1, x=5, y=5), base=1))
    # Based on version 1, but only p-1 changed since: rule 2.
    reply, _ = apply(ws, change("r-3", op("move", "p-2", 1, x=9, y=9), base=1))
    assert (reply["result"], reply["version"]) == ("applied", 3)


def test_versions_and_seq_rise_once_per_transaction(ws: Workspace) -> None:
    apply(ws, change("r-1", add(), add(), add()))
    apply(ws, change("r-2", add(target="other"), target="other"))
    assert (ws.canvas("rota")["version"], ws.canvas("other")["version"], ws.seq) == (
        1,
        1,
        2,
    )


# --- rejections ------------------------------------------------------------------


def assert_rejected(
    ws: Workspace,
    message: dict,
    code: str,
    *,
    conflicts: list[str] | None = None,
    target: str = "rota",
    can_write: bool = True,
    request_id: str | None = None,
) -> None:
    before = (ws.canvas(target), ws.seq, ws.snapshot())
    reply, event = apply(ws, message, can_write=can_write)
    assert event is None
    expected = {
        "type": "layout_result",
        "request_id": request_id or message["request_id"],
        "result": "rejected",
        "code": code,
        "current": before[0],
    }
    if conflicts is not None:
        expected["conflicts"] = conflicts
    assert reply == expected
    assert (ws.canvas(target), ws.seq, ws.snapshot()) == before


def test_a_view_only_device_cannot_change_the_layout(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    assert_rejected(ws, change("r-2", add()), "view_only", can_write=False)


def test_a_stale_panel_rev_rejects_the_whole_message(ws: Workspace, path: Path) -> None:
    apply(ws, change("r-1", add(), add()))
    apply(ws, change("r-2", op("move", "p-2", 1, x=1, y=1)))
    file_before = path.read_bytes()
    assert_rejected(
        ws,
        change(
            "r-3",
            op("move", "p-1", 1, x=5, y=5),
            op("resize", "p-2", 1, w=10, h=10),
            add(),
        ),
        "layout_conflict",
        conflicts=["p-2"],
    )
    assert path.read_bytes() == file_before
    reply, _ = apply(ws, change("r-4", add()))
    assert reply["added"] == ["p-3"]  # the rejected add took no id


def test_a_removed_panel_is_a_conflict_and_never_comes_back(ws: Workspace) -> None:
    apply(ws, change("r-1", add(), add()))
    apply(ws, change("r-2", op("remove", "p-1", 1)))
    assert_rejected(
        ws,
        change(
            "r-3",
            op("move", "p-1", 1, x=0, y=0),
            op("raise", "p-9", 1),
            op("move", "p-2", 7, x=0, y=0),
        ),
        "layout_conflict",
        conflicts=["p-1", "p-9", "p-2"],
    )
    assert "p-1" not in ws.canvas("rota")["panels"]


@pytest.mark.parametrize(
    "bad",
    [
        {
            "op": "add",
            "kind": "browser",
            "ref": {"target": "rota"},
            "x": 0,
            "y": 0,
            "w": 1,
            "h": 1,
        },
        {
            "op": "add",
            "kind": "log",
            "ref": {"target": "other"},
            "x": 0,
            "y": 0,
            "w": 1,
            "h": 1,
        },
    ],
)
def test_a_bad_add_is_invalid(ws: Workspace, bad: dict) -> None:
    assert_rejected(ws, change("r-1", bad), "layout_invalid")


def test_a_base_version_from_the_future_is_invalid(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    assert_rejected(ws, change("r-2", add(), base=2), "layout_invalid")


def test_the_same_panel_twice_in_one_message_is_invalid(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    assert_rejected(
        ws,
        change("r-2", op("move", "p-1", 1, x=1, y=1), op("raise", "p-1", 1)),
        "layout_invalid",
    )


def test_more_than_max_panels_is_invalid(ws: Workspace) -> None:
    for start in range(0, MAX_PANELS, 64):
        reply, _ = apply(ws, change(f"r-{start}", *[add() for _ in range(64)]))
        assert reply["result"] == "applied"
    assert len(ws.canvas("rota")["panels"]) == MAX_PANELS
    assert_rejected(ws, change("r-more", add()), "layout_invalid")
    # Removing one makes room again, in the same message as the add.
    reply, _ = apply(ws, change("r-swap", op("remove", "p-1", 1), add()))
    assert reply["result"] == "applied"


def test_invalid_comes_before_conflict(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    assert_rejected(
        ws,
        change("r-2", op("move", "p-1", 9, x=1, y=1), add("browser")),
        "layout_invalid",
    )


def test_view_only_comes_before_invalid(ws: Workspace) -> None:
    assert_rejected(ws, change("r-1", add("browser")), "view_only", can_write=False)


def valid_change() -> dict:
    return change("r-1", add())


def mutate(**edits: object) -> dict:
    message = valid_change()
    for key, value in edits.items():
        if value is None:
            message.pop(key)
        else:
            message[key] = value
    return message


BAD_MESSAGES = [
    mutate(type="layout_changes"),
    mutate(target=None),
    mutate(target="bad target"),
    mutate(base_version=-1),
    mutate(base_version=True),
    mutate(base_version=1.5),
    mutate(changes=[]),
    mutate(changes=[add() for _ in range(65)]),
    mutate(changes=[{"op": "spin", "panel_id": "p-1", "base_rev": 1}]),
    mutate(changes=[{**add(), "z": 3}]),
    mutate(changes=[{**add(), "w": 0}]),
    mutate(changes=[{**add(), "x": 1000001}]),
    mutate(changes=[{"op": "move", "panel_id": "p-1", "base_rev": 0, "x": 0, "y": 0}]),
    mutate(changes=[{"op": "move", "panel_id": "p-1", "base_rev": 1, "x": 0}]),
    mutate(changes="not a list"),
    mutate(extra=1),
]


@pytest.mark.parametrize("message", BAD_MESSAGES)
def test_a_message_off_the_contract_is_a_bad_message(
    ws: Workspace, message: dict
) -> None:
    with pytest.raises(jsonschema.ValidationError):
        LAYOUT_CHANGE.validate(message)
    target = message.get("target")
    current_target = target if target == "rota" else "nowhere"
    assert_rejected(ws, message, "bad_message", target=current_target)


@pytest.mark.parametrize("request_id", [None, "", "bad id", 7])
def test_an_unreadable_request_id_is_answered_with_a_dash(
    ws: Workspace, request_id: object
) -> None:
    message = mutate(request_id=request_id)
    reply, event = apply(ws, message)
    assert event is None
    assert (reply["request_id"], reply["code"]) == ("-", "bad_message")


def test_a_message_that_is_not_an_object_is_a_bad_message(ws: Workspace) -> None:
    reply, event = apply(ws, ["layout_change"])  # type: ignore[arg-type]
    assert event is None
    assert reply == {
        "type": "layout_result",
        "request_id": "-",
        "result": "rejected",
        "code": "bad_message",
        "current": {"version": 0, "panels": {}},
    }


def test_the_message_is_not_changed(ws: Workspace) -> None:
    message = change("r-1", add(), add("log"))
    copied = copy.deepcopy(message)
    apply(ws, message)
    assert message == copied


# --- idempotent add ----------------------------------------------------------------


def test_a_repeated_add_returns_the_first_reply(ws: Workspace) -> None:
    first, event = apply(ws, change("r-1", add()), conn_gen=4)
    assert event is not None
    again, event = apply(ws, change("r-1", add()), conn_gen=4)
    assert (again, event) == (first, None)
    assert len(ws.canvas("rota")["panels"]) == 1
    assert ws.seq == 1


def test_another_connection_with_the_same_request_id_adds_again(ws: Workspace) -> None:
    apply(ws, change("r-1", add()), conn_gen=4)
    reply, event = apply(ws, change("r-1", add()), conn_gen=5)
    assert reply["added"] == ["p-2"]
    assert event is not None


def test_a_rejected_add_is_not_remembered(ws: Workspace) -> None:
    assert_rejected(ws, change("r-1", add()), "view_only", can_write=False)
    reply, _ = apply(ws, change("r-1", add()))
    assert reply["result"] == "applied"


def test_a_message_without_add_is_not_remembered(ws: Workspace) -> None:
    apply(ws, change("r-0", add()))
    apply(ws, change("r-1", op("move", "p-1", 1, x=1, y=1)))
    reply, event = apply(ws, change("r-1", op("move", "p-1", 2, x=2, y=2)))
    assert (reply["result"], reply["version"]) == ("applied", 3)
    assert event is not None


def test_permission_comes_before_a_repeated_add(ws: Workspace) -> None:
    first, _ = apply(ws, change("r-1", add()), conn_gen=4)
    again, event = apply(ws, change("r-1", add()), conn_gen=4, can_write=False)
    assert again["result"] == "rejected"
    assert again["code"] == "view_only"
    assert event is None
    assert first["result"] == "applied"


def test_only_the_last_64_request_ids_are_remembered(ws: Workspace) -> None:
    for n in range(65):
        apply(ws, change(f"r-{n}", add()), conn_gen=2)
    count = len(ws.canvas("rota")["panels"])
    again, event = apply(ws, change("r-64", add()), conn_gen=2)
    assert event is None
    reply, event = apply(ws, change("r-0", add()), conn_gen=2)
    assert event is not None
    assert len(ws.canvas("rota")["panels"]) == count + 1
    assert again["added"] == ["p-65"]


# --- save failure ------------------------------------------------------------------


def test_a_failed_save_applies_nothing(
    ws: Workspace, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apply(ws, change("r-1", add()))
    before = (ws.canvas("rota"), ws.seq, ws.snapshot(), path.read_bytes())

    def fail(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(SaveError):
        ws.apply(
            change("r-2", op("move", "p-1", 1, x=3, y=3), add()),
            conn_gen=1,
            can_write=True,
        )
    assert (ws.canvas("rota"), ws.seq, ws.snapshot(), path.read_bytes()) == before
    assert sorted(p.name for p in path.parent.iterdir()) == [STATE_FILE]
    monkeypatch.undo()
    reply, event = apply(ws, change("r-2", add()))
    assert reply["added"] == ["p-2"]
    assert event is not None and event["seq"] == 2


# --- input lock --------------------------------------------------------------------


def test_the_input_lock_event(ws: Workspace) -> None:
    assert ws.set_input_lock(False) is None
    event = checked(ws.set_input_lock(True))
    assert event == {
        "type": "event",
        "stream_gen": 1,
        "seq": 1,
        "kind": "input_lock",
        "input_locked": True,
    }
    assert ws.input_locked is True
    assert ws.set_input_lock(True) is None
    assert ws.seq == 1


# --- resume ------------------------------------------------------------------------


def test_resume_without_events_sends_a_snapshot(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    events, follow = ws.resume(None)
    assert events == {"stream_gen": 1, "mode": "snapshot", "from_seq": 1}
    assert follow == [ws.snapshot()]


def test_resume_replays_what_was_missed(ws: Workspace) -> None:
    _, first = apply(ws, change("r-1", add()))
    _, second = apply(ws, change("r-2", op("move", "p-1", 1, x=1, y=1)))
    third = ws.set_input_lock(True)
    assert ws.resume((1, 1)) == (
        {"stream_gen": 1, "mode": "replay", "from_seq": 1},
        [second, third],
    )
    assert ws.resume((1, 3)) == ({"stream_gen": 1, "mode": "replay", "from_seq": 3}, [])
    assert ws.resume((1, 0)) == (
        {"stream_gen": 1, "mode": "replay", "from_seq": 0},
        [first, second, third],
    )


@pytest.mark.parametrize("events", [(2, 1), (1, 4), (1, -1), (0, 0)])
def test_resume_outside_the_stream_sends_a_snapshot(
    ws: Workspace, events: tuple[int, int]
) -> None:
    apply(ws, change("r-1", add()))
    apply(ws, change("r-2", add()))
    apply(ws, change("r-3", add()))
    assert ws.resume(events) == (
        {"stream_gen": 1, "mode": "snapshot", "from_seq": 3},
        [ws.snapshot()],
    )


def test_resume_past_the_kept_events_sends_a_snapshot(path: Path) -> None:
    path.parent.mkdir()
    ws = load(path, keep_events=2)
    for n in range(4):
        ws.set_input_lock(n % 2 == 0)
    assert ws.seq == 4
    assert ws.resume((1, 1))[0]["mode"] == "snapshot"
    events, follow = ws.resume((1, 2))
    assert events["mode"] == "replay"
    assert [event["seq"] for event in follow] == [3, 4]


def test_resume_after_a_restart_sends_a_snapshot(ws: Workspace, path: Path) -> None:
    apply(ws, change("r-1", add()))
    again = load(path)
    events, follow = again.resume((1, 1))
    assert events == {"stream_gen": 2, "mode": "snapshot", "from_seq": 0}
    assert follow == [again.snapshot()]


def test_replayed_events_are_copies(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    _, follow = ws.resume((1, 0))
    follow[0]["panels"].clear()
    assert ws.resume((1, 0))[1][0]["panels"] != {}


def test_every_kept_event_and_canvas_fits_the_contract(ws: Workspace) -> None:
    apply(ws, change("r-1", add(), add("log"), add("task"), add("board")))
    apply(ws, change("r-2", op("remove", "p-2", 1), op("raise", "p-1", 1)))
    ws.set_input_lock(True)
    _, follow = ws.resume((1, 0))
    for event in follow:
        checked(event)
    CANVAS.validate(ws.canvas("rota"))
    checked(ws.snapshot())


# --- review additions (Claude explorer review of the test commit) -------------


def test_a_lost_file_never_reuses_a_stream_generation(path: Path) -> None:
    path.parent.mkdir()
    first = Workspace.load(path, now=lambda: 1_800_000_000.5)
    assert first.stream_gen == 1_800_000_000
    path.unlink()
    second = Workspace.load(path, now=lambda: 1_800_000_100.0)
    assert second.stream_gen == 1_800_000_100
    third = Workspace.load(path, now=lambda: 5.0)  # a clock that went back
    assert third.stream_gen == 1_800_000_101
    assert saved(path)["stream_gen"] == 1_800_000_101


def test_an_unsupported_file_still_gets_a_newer_generation(path: Path) -> None:
    path.parent.mkdir()
    path.write_bytes(b"broken")
    ws = Workspace.load(path, now=lambda: 1_800_000_000.0)
    assert ws.stream_gen == 1_800_000_000
    assert ws.preserved is not None


def test_a_normal_load_preserves_nothing(ws: Workspace, path: Path) -> None:
    assert load(path).preserved is None


@pytest.mark.parametrize(
    "content",
    [
        b'{"format": true, "stream_gen": 1, "next_panel": 1, "canvases": {}}',
        b'{"format": 1, "stream_gen": 1, "next_panel": 2, "canvases": {}, "x": 1}',
        b'{"format": 1, "stream_gen": 1, "next_panel": 2, "canvases":'
        b' {"rota": {"version": 1, "panels": {"p-2": {"kind": "log",'
        b' "ref": {"target": "rota"}, "x": 0, "y": 0, "w": 1, "h": 1,'
        b' "z": 0, "rev": 1}}}}}',
        b'{"format": 1, "stream_gen": 1, "next_panel": 5, "canvases":'
        b' {"rota": {"version": 1, "panels": {"panel": {"kind": "log",'
        b' "ref": {"target": "rota"}, "x": 0, "y": 0, "w": 1, "h": 1,'
        b' "z": 0, "rev": 1}}}}}',
        b'{"format": 1, "stream_gen": 1, "next_panel": 1, "canvases":'
        b' {"bad target": {"version": 0, "panels": {}}}}',
    ],
)
def test_more_unsupported_files(path: Path, content: bytes) -> None:
    path.parent.mkdir()
    path.write_bytes(content)
    ws = load(path)
    assert ws.preserved == path.with_name(STATE_FILE + ".unsupported")
    assert ws.preserved.read_bytes() == content


def test_a_consistent_file_with_high_ids_loads(path: Path) -> None:
    path.parent.mkdir()
    panel = {
        "kind": "log",
        "ref": {"target": "rota"},
        "x": 0,
        "y": 0,
        "w": 1,
        "h": 1,
        "z": 0,
        "rev": 4,
    }
    path.write_text(
        json.dumps(
            {
                "format": 1,
                "stream_gen": 3,
                "next_panel": 8,
                "canvases": {"rota": {"version": 9, "panels": {"p-7": panel}}},
            }
        )
    )
    ws = load(path)
    assert (ws.preserved, ws.stream_gen) == (None, 4)
    assert ws.canvas("rota") == {"version": 9, "panels": {"p-7": panel}}
    reply, _ = apply(ws, change("r-1", add(), base=9))
    assert reply["added"] == ["p-8"]


def test_untouched_panels_keep_their_rev_and_stay_out_of_the_event(
    ws: Workspace,
) -> None:
    apply(ws, change("r-1", add(), add(), add()))
    _, event = apply(ws, change("r-2", op("move", "p-2", 1, x=4, y=4)))
    assert event is not None
    assert set(event["panels"]) == {"p-2"}
    panels = ws.canvas("rota")["panels"]
    assert [panels[i]["rev"] for i in ("p-1", "p-2", "p-3")] == [1, 2, 1]
    _, event = apply(ws, change("r-3", op("remove", "p-1", 1)))
    assert event is not None
    assert event["panels"] == {"p-1": None}
    panels = ws.canvas("rota")["panels"]
    assert [panels[i]["rev"] for i in ("p-2", "p-3")] == [2, 1]


@pytest.mark.parametrize("edge", ["x", "y"])
def test_resize_from_one_edge(ws: Workspace, edge: str) -> None:
    apply(ws, change("r-1", add(x=100, y=100)))
    apply(ws, change("r-2", op("resize", "p-1", 1, w=50, h=60, **{edge: 7})))
    panel = ws.canvas("rota")["panels"]["p-1"]
    expected = {"x": 100, "y": 100, "w": 50, "h": 60}
    expected[edge] = 7
    assert {k: panel[k] for k in expected} == expected


def test_a_panel_added_in_the_same_message_cannot_be_named(ws: Workspace) -> None:
    assert_rejected(
        ws,
        change("r-1", add(), op("move", "p-1", 1, x=1, y=1)),
        "layout_conflict",
        conflicts=["p-1"],
    )


def test_z_belongs_to_each_canvas(ws: Workspace) -> None:
    apply(ws, change("r-1", add(), add(), add()))
    reply, _ = apply(ws, change("r-2", add(target="other"), target="other"))
    assert ws.canvas("other")["panels"][reply["added"][0]]["z"] == 0
    apply(ws, change("r-3", add(target="other"), target="other"))
    apply(ws, change("r-4", op("raise", "p-4", 1), target="other"))
    assert ws.canvas("other")["panels"]["p-4"]["z"] == 2
    assert max(p["z"] for p in ws.canvas("rota")["panels"].values()) == 2


def test_the_panel_limit_is_per_target(ws: Workspace) -> None:
    for start in range(0, MAX_PANELS, 64):
        apply(ws, change(f"r-{start}", *[add() for _ in range(64)]))
    reply, _ = apply(ws, change("r-other", add(target="other"), target="other"))
    assert reply["result"] == "applied"


def test_a_failed_save_leaves_no_event(
    ws: Workspace, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apply(ws, change("r-1", add()))
    sources: list[Path] = []

    def fail(src: object, dst: object) -> None:
        sources.append(Path(str(src)))
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(SaveError):
        ws.apply(change("r-2", add()), conn_gen=1, can_write=True)
    with pytest.raises(SaveError):
        ws.apply(change("r-3", op("raise", "p-1", 1)), conn_gen=1, can_write=True)
    assert ws.resume((1, 1)) == ({"stream_gen": 1, "mode": "replay", "from_seq": 1}, [])
    assert [src.parent for src in sources] == [path.parent, path.parent]
    monkeypatch.undo()
    # The failed add was not remembered as applied.
    reply, event = apply(ws, change("r-2", add()))
    assert event is not None and reply["added"] == ["p-2"]


def test_the_temporary_file_sits_beside_the_state_file(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.parent.mkdir()
    real = os.replace
    sources: list[Path] = []

    def spy(src: object, dst: object) -> None:
        sources.append(Path(str(src)))
        real(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", spy)
    ws = load(path)
    apply(ws, change("r-1", add()))
    assert [src.parent for src in sources] == [path.parent, path.parent]


def test_returned_messages_are_copies(ws: Workspace) -> None:
    reply, event = apply(ws, change("r-1", add()), conn_gen=3)
    assert event is not None
    event["panels"].clear()
    event["seq"] = 99
    reply["added"].append("p-99")
    lock = ws.set_input_lock(True)
    assert lock is not None
    lock["input_locked"] = False
    _, follow = ws.resume((1, 0))
    assert follow[0]["panels"] != {} and follow[0]["seq"] == 1
    assert follow[1]["input_locked"] is True
    again, _ = apply(ws, change("r-1", add()), conn_gen=3)
    assert again["added"] == ["p-1"]


def test_the_oldest_remembered_request_id_is_the_65th_back(ws: Workspace) -> None:
    for n in range(65):
        apply(ws, change(f"r-{n}", add()), conn_gen=2)
    again, event = apply(ws, change("r-1", add()), conn_gen=2)
    assert (again["added"], event) == (["p-2"], None)


def test_a_bad_message_shows_the_current_canvas_of_its_target(ws: Workspace) -> None:
    apply(ws, change("r-1", add()))
    message = mutate(base_version=-1)
    reply, event = apply(ws, message)
    assert event is None
    assert reply["code"] == "bad_message"
    assert reply["current"] == ws.canvas("rota")
    assert reply["current"]["panels"] != {}


def test_a_bad_message_comes_before_view_only(ws: Workspace) -> None:
    reply, _ = apply(ws, mutate(base_version=-1), can_write=False)
    assert reply["code"] == "bad_message"


def test_a_repeated_add_comes_before_the_content_check(ws: Workspace) -> None:
    for start in range(0, MAX_PANELS - 64, 64):
        apply(ws, change(f"r-{start}", *[add() for _ in range(64)]), conn_gen=6)
    first, _ = apply(ws, change("r-last", *[add() for _ in range(64)]), conn_gen=6)
    assert first["result"] == "applied"
    again, event = apply(ws, change("r-last", *[add() for _ in range(64)]), conn_gen=6)
    assert (again, event) == (first, None)
