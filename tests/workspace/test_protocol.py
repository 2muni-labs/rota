"""The shared workspace protocol contract, schemas/workspace (h-ws-protocol).

Technical design 4.15 (messages) defines the protocol; these tests keep the
schema, its examples and the code table in step. The server, terminal, input
and state tasks build on this file and add their own message tests.
"""

import json
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "schemas" / "workspace"
SCHEMA_FILE = CONTRACT / "protocol.v1.json"
EXAMPLES = CONTRACT / "examples"
INVALID = EXAMPLES / "invalid"
DESIGN = ROOT / "docs" / "design" / "기술 설계.md"


def schema() -> dict[str, object]:
    return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))


def validator(definition: str | None = None) -> jsonschema.Draft202012Validator:
    """Validate against the whole protocol, or against one of its $defs."""
    s = schema()
    if definition is not None:
        s.pop("oneOf")
        s["$ref"] = f"#/$defs/{definition}"
    return jsonschema.Draft202012Validator(s)


def examples(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.json"))


def message_defs(side: str) -> list[str]:
    defs = schema()["$defs"]
    assert isinstance(defs, dict)
    return [name for name in defs if name.startswith(f"{side}.")]


def definition_of(path: Path) -> str:
    """Name the $defs entry an example file is for.

    client.term_input.json and client.term_input.<case>.json are for
    client.term_input.
    """
    parts = path.stem.split(".")
    if parts[0] == "output_header":
        return "output_header"
    return ".".join(parts[:2])


def test_the_schema_is_valid_draft_2020_12() -> None:
    s = schema()
    jsonschema.Draft202012Validator.check_schema(s)
    assert s["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert (
        s["$id"]
        == "https://github.com/2muni-labs/rota/schemas/workspace/protocol.v1.json"
    )


def test_the_contract_holds_only_the_protocol_and_its_examples() -> None:
    assert sorted(p.name for p in CONTRACT.iterdir()) == [
        "examples",
        "protocol.v1.json",
    ]
    assert sorted(p.name for p in EXAMPLES.iterdir() if p.is_dir()) == ["invalid"]


@pytest.mark.parametrize("path", examples(EXAMPLES), ids=lambda p: p.stem)
def test_each_example_matches_its_own_definition(path: Path) -> None:
    body = json.loads(path.read_text(encoding="utf-8"))
    name = definition_of(path)
    assert name in schema()["$defs"], name
    validator(name).validate(body)
    if name != "output_header":
        # A message must match the whole protocol too, as exactly one side.
        validator().validate(body)
        assert body["type"] == name.split(".")[1]


@pytest.mark.parametrize("side", ["client", "server"])
def test_every_message_has_an_example(side: str) -> None:
    covered = {definition_of(p) for p in examples(EXAMPLES)}
    assert set(message_defs(side)) <= covered


def test_the_sides_list_every_message_definition() -> None:
    defs = schema()["$defs"]
    for side in ("client", "server"):
        listed = [ref["$ref"].removeprefix("#/$defs/") for ref in defs[side]["oneOf"]]
        assert listed == message_defs(side)


def test_message_types_are_unique_within_a_side() -> None:
    for side in ("client", "server"):
        types = [name.split(".")[1] for name in message_defs(side)]
        assert len(types) == len(set(types))


def test_client_messages_reject_unknown_fields() -> None:
    defs = schema()["$defs"]
    for name in message_defs("client"):
        assert defs[name].get("additionalProperties") is False, name


@pytest.mark.parametrize("path", examples(INVALID), ids=lambda p: p.stem)
def test_each_invalid_example_is_rejected(path: Path) -> None:
    body = json.loads(path.read_text(encoding="utf-8"))
    assert list(validator().iter_errors(body)), path.name


def test_every_code_is_described_in_the_technical_design() -> None:
    text = DESIGN.read_text(encoding="utf-8")
    defs = schema()["$defs"]
    names = set(defs["code"]["enum"])
    names |= set(defs["input_state"]["properties"]["reason"]["enum"])
    names |= set(defs["server.term_reset"]["properties"]["reason"]["enum"])
    missing = sorted(n for n in names if f"| `{n}` |" not in text)
    assert missing == []


def test_input_closed_reasons_are_codes() -> None:
    defs = schema()["$defs"]
    reasons = set(defs["input_state"]["properties"]["reason"]["enum"])
    assert reasons <= set(defs["code"]["enum"])


def test_input_results_never_ask_for_a_resend() -> None:
    """applied, rejected and unknown are the only results (security design 4)."""
    defs = schema()["$defs"]
    results: set[str] = set()
    for branch in defs["server.input_result"]["oneOf"]:
        prop = branch["properties"]["result"]
        results |= set(prop.get("enum", [prop.get("const")]))
    assert results == {"applied", "rejected", "unknown"}


def test_layout_changes_have_no_whole_canvas_overwrite() -> None:
    defs = schema()["$defs"]
    ops = {branch["properties"]["op"]["const"] for branch in defs["change"]["oneOf"]}
    assert ops == {"add", "move", "resize", "raise", "remove"}
