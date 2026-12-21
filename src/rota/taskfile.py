"""Parse and validate task spec front matter."""

import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from rota.config import (
    ConfigError,
    TargetNameError,
    validate_target_name,
    validate_task_id,
)
from rota.models import Effort, Grade, Lane


class TaskFileError(Exception):
    """A task spec is invalid."""


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskSpec:
    """A parsed task spec."""

    id: str
    title: str
    target: str
    grade: Grade
    lane: Lane
    model: str
    timeout_min: int
    modify: tuple[str, ...]
    read: tuple[str, ...]
    verify: str
    depends_on: tuple[str, ...]
    body: str
    effort: Effort | None = None
    tests: str | None = None
    review: bool = False
    milestone: str | None = None
    replaces: str | None = None


def _validate_id(value: object) -> None:
    try:
        validate_task_id(value)
    except ConfigError as exc:
        raise TaskFileError("Invalid task id") from exc


def _paths(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise TaskFileError("Paths must be a nonempty list")
    for path in value:
        if (
            not isinstance(path, str)
            or not path
            or path.startswith(("/", "~"))
            or "\\" in path
            or any(part in ("", "..") for part in path.split("/"))
        ):
            raise TaskFileError("Invalid repository path")
    return tuple(value)


def parse_task(text: str) -> TaskSpec:
    """Parse a task spec and validate everything that needs no target settings."""
    if not isinstance(text, str):
        raise TaskFileError("Task must be text")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "+++":
        raise TaskFileError("Missing front matter")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "+++"), None)
    if end is None:
        raise TaskFileError("Unclosed front matter")
    try:
        data = tomllib.loads("".join(lines[1:end]))
    except ValueError as exc:
        raise TaskFileError("Invalid front matter TOML") from exc
    required = {
        "id",
        "title",
        "target",
        "grade",
        "lane",
        "model",
        "timeout_min",
        "modify",
        "read",
        "verify",
        "depends_on",
    }
    optional = {"effort", "tests", "review", "milestone", "replaces"}
    if not required <= data.keys() or data.keys() - (required | optional):
        raise TaskFileError("Missing or unknown task field")
    review = data.get("review", False)
    if type(review) is not bool:
        raise TaskFileError("review must be a boolean")
    title = data["title"]
    if (
        not isinstance(title, str)
        or not 1 <= len(title) <= 72
        or title != title.strip()
        or any(not " " <= char <= "~" for char in title)
    ):
        raise TaskFileError("Invalid task title")
    _validate_id(data["id"])
    milestone = data.get("milestone")
    if "milestone" in data and (
        not isinstance(milestone, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", milestone) is None
    ):
        raise TaskFileError("Invalid milestone")
    replaces = data.get("replaces")
    if "replaces" in data:
        _validate_id(replaces)
        if replaces == data["id"]:
            raise TaskFileError("Task cannot replace itself")
    try:
        validate_target_name(data["target"])
    except TargetNameError as exc:
        raise TaskFileError("Invalid target") from exc
    try:
        grade = Grade(data["grade"])
        lane = Lane(data["lane"])
        effort = Effort(data["effort"]) if "effort" in data else None
    except (ValueError, TypeError) as exc:
        raise TaskFileError("Invalid grade, lane or effort") from exc
    timeout = data["timeout_min"]
    if type(timeout) is not int or timeout <= 0:
        raise TaskFileError("Timeout must be a positive integer")
    verify = data["verify"]
    if not isinstance(verify, str) or not verify.strip():
        raise TaskFileError("verify must be a nonblank string")
    modify = _paths(data["modify"])
    read = _paths(data["read"])
    dependencies = data["depends_on"]
    if not isinstance(dependencies, list):
        raise TaskFileError("depends_on must be a list")
    for dependency in dependencies:
        _validate_id(dependency)
        if dependency == data["id"]:
            raise TaskFileError("Task cannot depend on itself")
    if "tests" in data and (data["tests"] != "none" or grade != Grade.L1):
        raise TaskFileError("tests may only be none on L1")
    claude = {
        Grade.L1: ("haiku", None),
        Grade.L2: ("sonnet", None),
        Grade.L3: ("sonnet", Effort.HIGH),
        Grade.L3R: ("opus", None),
    }
    pair = (data["model"], effort)
    codex_match = (
        isinstance(data["model"], str)
        and re.fullmatch(r"[a-z0-9][a-z0-9.-]*", data["model"]) is not None
        and data["model"] not in ("haiku", "sonnet", "opus")
        and effort is not None
    )
    claude_match = pair == claude[grade]
    if not (
        (lane in (Lane.B, Lane.D) and codex_match)
        or (lane in (Lane.C, Lane.D) and claude_match)
    ):
        raise TaskFileError("Model and effort do not match grade and lane")
    return TaskSpec(
        id=data["id"],
        title=title,
        target=data["target"],
        grade=grade,
        lane=lane,
        model=data["model"],
        effort=effort,
        timeout_min=timeout,
        modify=modify,
        read=read,
        verify=verify,
        depends_on=tuple(dependencies),
        body="".join(lines[end + 1 :]),
        tests=data.get("tests"),
        review=review,
        milestone=milestone,
        replaces=replaces,
    )


def load_task(path: Path) -> TaskSpec:
    """Read a task spec file whose stem must equal the spec's id."""
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            text = stream.read()
    except (OSError, ValueError) as exc:
        raise TaskFileError("Cannot read task file") from exc
    spec = parse_task(text)
    if path.stem != spec.id:
        raise TaskFileError("Task filename must match its id")
    return spec


def check_modify(
    modify: Iterable[str],
    shared_paths: Iterable[str],
    test_paths: Iterable[str] = ("tests/",),
) -> None:
    """Raise TaskFileError if a modify glob can reach a shared or test path."""
    protected = [
        path.casefold().removesuffix("/**").removesuffix("/")
        for path in (*shared_paths, *test_paths)
    ]
    for original in modify:
        glob = original.casefold()
        pieces = glob.split("/")
        for name in protected:
            direct = glob == name or glob.startswith(name + "/")
            broad = len(pieces) > 1 and any(c in pieces[0] for c in "*?")
            single = False
            if len(pieces) == 1 and "/" not in name:
                pattern = re.escape(glob).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
                single = re.fullmatch(pattern, name) is not None
            if direct or broad or single:
                raise TaskFileError(f"modify glob reaches a protected path: {original}")
