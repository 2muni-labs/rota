"""explore --form: task drafts and failure investigations (design 4.16, ADR 0040)."""
# ruff: noqa: F811 - fixtures imported from test_runner are used as parameters

import copy
import json
from pathlib import Path

import jsonschema
import pytest

from rota.config import TargetPaths
from rota.explore import (
    ExploreForm,
    ExploreOutcome,
    ExploreRun,
    check_answer,
    explore_prompt,
    explore_root,
    run_explore,
)
from test_explore import EID, EXPLORE_MODEL, QUESTION, answer, claim, question_file
from test_runner import (  # noqa: F401 - fixtures used by name
    HUB,
    home,
    isolated_git,
    make_config,
    make_env,
    make_target,
    paths,
    repo,
    write,
)

SCHEMAS = Path(__file__).resolve().parents[2] / "schemas"


# Helpers


def draft(**extra: object) -> dict:
    return {
        "purpose": "explore에 형식 선택을 더한다.",
        "grade": {"value": "L3", "reason": "안전 장치 경로를 바꾼다."},
        "modify": ["src/rota/explore.py", "src/rota/cli.py"],
        "read": ["src/rota/**", "tests/**"],
        "interfaces": ["def explore_prompt(explore_id, question, form) -> str"],
        "done": ["형식별 답을 검사한다."],
        "verify": ".venv/bin/python -m pytest tests/review_pr",
        "depends_on": ["m-explore"],
        **extra,
    }


def task_answer(eid: str = EID, **extra: object) -> dict:
    return {
        "explore_id": eid,
        "form": "task",
        "draft": draft(),
        "claims": [claim()],
        "unresolved": [],
        **extra,
    }


def investigation(**extra: object) -> dict:
    return {
        "task_id": "m-explore-forms",
        "failure": "G2에서 test_explore가 실패했다.",
        "reproduce": [".venv/bin/python -m pytest tests/review_pr/test_explore.py"],
        "minimal_case": "빈 질문으로 check_answer를 부른다.",
        "causes": [claim("src/app.py", 2, statement="두 번째 줄이 원인 후보다.")],
        "decisions": ["재시도할지 폐기할지"],
        **extra,
    }


def investigate_answer(eid: str = EID, **extra: object) -> dict:
    return {
        "explore_id": eid,
        "form": "investigate",
        "investigation": investigation(),
        "claims": [claim()],
        "unresolved": ["재현 시간 미확인"],
        **extra,
    }


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "root"
    write(path / "src" / "app.py", "one\ntwo\nthree\n")
    return path


def check(value: object, root: Path, form: ExploreForm, eid: str = EID) -> dict:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return check_answer(text, explore_id=eid, root=root, form=form)


def schema(name: str) -> dict:
    return json.loads((SCHEMAS / name).read_text(encoding="utf-8"))


def with_draft(**changes: object) -> dict:
    value = task_answer()
    value["draft"] = {**value["draft"], **changes}
    return value


def without_draft_key(key: str) -> dict:
    value = task_answer()
    del value["draft"][key]
    return value


def with_investigation(**changes: object) -> dict:
    value = investigate_answer()
    value["investigation"] = {**value["investigation"], **changes}
    return value


def without_investigation_key(key: str) -> dict:
    value = investigate_answer()
    del value["investigation"][key]
    return value


# Forms and prompts


def test_the_forms_are_the_designed_values() -> None:
    assert [form.value for form in ExploreForm] == ["answer", "task", "investigate"]


def test_the_default_prompt_is_the_answer_prompt() -> None:
    assert explore_prompt(EID, QUESTION) == explore_prompt(
        EID, QUESTION, ExploreForm.ANSWER
    )
    assert '"form"' not in explore_prompt(EID, QUESTION)


# The answer prompt of rota 0.30.0, character for character (ADR 0040: the
# default form is unchanged).
ANSWER_PROMPT_0300 = (
    'Explore id: "q1"\n'
    "Read the repository to answer the question below. Do not modify any files.\n"
    "Your final message must be exactly one JSON object with these fields:\n"
    '- "explore_id": "q1"\n'
    '- "claims": an array of at most 40 objects, each containing "statement" '
    '(one fact in Korean, 1-600 characters), "path" (a path relative to the '
    'working directory using forward slashes, 1-300 characters), "line" (an '
    'integer line number starting at 1), and "method" ("read" or "grep"). '
    "Cite existing files and lines.\n"
    '- "unresolved": an array of at most 20 strings in Korean (1-300 characters '
    "each) describing what could not be confirmed.\n"
    "Use exactly these fields, with no Markdown fences or other text in the "
    "final message.\n\nQuestion:\n"
    "runner.py에서 프록시를 시작하는 함수는 무엇인가?\n"
)


def test_the_answer_prompt_is_the_0300_prompt() -> None:
    assert explore_prompt(EID, QUESTION) == ANSWER_PROMPT_0300
    assert explore_prompt(EID, QUESTION, ExploreForm.ANSWER) == ANSWER_PROMPT_0300


@pytest.mark.parametrize(
    ("form", "words"),
    [
        (
            ExploreForm.TASK,
            [
                '"form": "task"',
                '"draft"',
                '"purpose"',
                '"grade"',
                '"value"',
                '"reason"',
                '"L1"',
                '"L3R"',
                '"modify"',
                '"read"',
                '"interfaces"',
                '"done"',
                '"verify"',
                '"depends_on"',
                "tests/",
            ],
        ),
        (
            ExploreForm.INVESTIGATE,
            [
                '"form": "investigate"',
                '"investigation"',
                '"task_id"',
                '"failure"',
                '"reproduce"',
                '"minimal_case"',
                '"causes"',
                '"decisions"',
            ],
        ),
    ],
)
def test_a_form_prompt_names_its_fields(form: ExploreForm, words: list[str]) -> None:
    prompt = explore_prompt(EID, QUESTION, form)
    assert prompt.startswith(f'Explore id: "{EID}"\n')
    assert prompt.endswith(QUESTION)
    assert "Do not modify any files." in prompt
    for word in (
        *words,
        '"explore_id"',
        '"claims"',
        '"statement"',
        '"path"',
        '"line"',
        '"method"',
        '"unresolved"',
        "Korean",
    ):
        assert word in prompt, word


def test_the_three_prompts_differ() -> None:
    prompts = {explore_prompt(EID, QUESTION, form) for form in ExploreForm}
    assert len(prompts) == 3


# Valid answers and the schemas


def test_a_valid_draft_is_returned_as_parsed(root: Path) -> None:
    value = task_answer()
    assert check(value, root, ExploreForm.TASK) == value


def test_a_valid_investigation_is_returned_as_parsed(root: Path) -> None:
    value = investigate_answer()
    assert check(value, root, ExploreForm.INVESTIGATE) == value


def test_the_plain_answer_is_still_checked_as_before(root: Path) -> None:
    value = answer()
    assert check(value, root, ExploreForm.ANSWER) == value
    assert check_answer(json.dumps(value), explore_id=EID, root=root) == value


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("explore-task.json", task_answer()),
        ("explore-investigate.json", investigate_answer()),
        ("explore.json", answer()),
    ],
)
def test_the_valid_examples_conform_to_the_schemas(name: str, value: dict) -> None:
    jsonschema.Draft202012Validator.check_schema(schema(name))
    jsonschema.validate(value, schema(name))


@pytest.mark.parametrize(
    ("name", "top", "inner", "value"),
    [
        ("explore-task.json", "draft", "draft", task_answer()),
        (
            "explore-investigate.json",
            "investigation",
            "investigation",
            investigate_answer(),
        ),
    ],
)
def test_the_examples_use_exactly_the_schema_keys(
    name: str, top: str, inner: str, value: dict
) -> None:
    data = schema(name)
    assert set(data["required"]) == set(value)
    assert set(data["properties"][top]["required"]) == set(value[inner])


def test_the_minimal_draft_is_valid(root: Path) -> None:
    value = with_draft(read=[], interfaces=[], depends_on=[])
    value["claims"] = []
    assert check(value, root, ExploreForm.TASK) == value


def test_the_minimal_investigation_is_valid(root: Path) -> None:
    value = with_investigation(decisions=[])
    value["claims"] = []
    value["unresolved"] = []
    assert check(value, root, ExploreForm.INVESTIGATE) == value


# Form mismatches


@pytest.mark.parametrize(
    ("form", "value"),
    [
        (ExploreForm.ANSWER, task_answer()),
        (ExploreForm.ANSWER, investigate_answer()),
        (ExploreForm.TASK, answer()),
        (ExploreForm.TASK, investigate_answer()),
        (ExploreForm.INVESTIGATE, answer()),
        (ExploreForm.INVESTIGATE, task_answer()),
        (ExploreForm.TASK, task_answer(form="investigate")),
        (ExploreForm.TASK, task_answer(form="answer")),
        (ExploreForm.INVESTIGATE, investigate_answer(form="task")),
    ],
)
def test_an_answer_of_another_form_is_invalid(
    root: Path, form: ExploreForm, value: dict
) -> None:
    with pytest.raises(ValueError):
        check(value, root, form)


@pytest.mark.parametrize(
    ("form", "value"),
    [
        (ExploreForm.TASK, task_answer(eid="q2")),
        (ExploreForm.INVESTIGATE, investigate_answer(eid="q2")),
    ],
)
def test_a_form_answer_for_another_question_is_invalid(
    root: Path, form: ExploreForm, value: dict
) -> None:
    with pytest.raises(ValueError):
        check(value, root, form)


@pytest.mark.parametrize(
    "missing", ["explore_id", "form", "draft", "claims", "unresolved"]
)
def test_a_draft_missing_a_top_level_field_is_invalid(root: Path, missing: str) -> None:
    value = task_answer()
    del value[missing]
    with pytest.raises(ValueError):
        check(value, root, ExploreForm.TASK)


@pytest.mark.parametrize(
    "missing", ["explore_id", "form", "investigation", "claims", "unresolved"]
)
def test_an_investigation_missing_a_top_level_field_is_invalid(
    root: Path, missing: str
) -> None:
    value = investigate_answer()
    del value[missing]
    with pytest.raises(ValueError):
        check(value, root, ExploreForm.INVESTIGATE)


@pytest.mark.parametrize(
    ("form", "value"),
    [
        (ExploreForm.TASK, task_answer(extra=1)),
        (ExploreForm.INVESTIGATE, investigate_answer(extra=1)),
        (ExploreForm.TASK, task_answer(investigation=investigation())),
        (ExploreForm.INVESTIGATE, investigate_answer(draft=draft())),
    ],
)
def test_an_extra_top_level_field_is_invalid(
    root: Path, form: ExploreForm, value: dict
) -> None:
    with pytest.raises(ValueError):
        check(value, root, form)


@pytest.mark.parametrize("value", [[], "draft", None, 1])
def test_a_draft_that_is_not_an_object_is_invalid(root: Path, value: object) -> None:
    with pytest.raises(ValueError):
        check(task_answer(draft=value), root, ExploreForm.TASK)


@pytest.mark.parametrize("value", [[], "x", None, 1])
def test_an_investigation_that_is_not_an_object_is_invalid(
    root: Path, value: object
) -> None:
    with pytest.raises(ValueError):
        check(investigate_answer(investigation=value), root, ExploreForm.INVESTIGATE)


# Draft fields


DRAFT_KEYS = [
    "purpose",
    "grade",
    "modify",
    "read",
    "interfaces",
    "done",
    "verify",
    "depends_on",
]


@pytest.mark.parametrize("missing", DRAFT_KEYS)
def test_a_draft_missing_a_field_is_invalid(root: Path, missing: str) -> None:
    with pytest.raises(ValueError):
        check(without_draft_key(missing), root, ExploreForm.TASK)


def test_a_draft_with_an_extra_field_is_invalid(root: Path) -> None:
    with pytest.raises(ValueError):
        check(with_draft(tests=["tests/x.py"]), root, ExploreForm.TASK)


@pytest.mark.parametrize(
    "changes",
    [
        {"purpose": ""},
        {"purpose": "가" * 601},
        {"purpose": 1},
        {"purpose": None},
        {"grade": "L2"},
        {"grade": {"value": "L4", "reason": "이유"}},
        {"grade": {"value": "l2", "reason": "이유"}},
        {"grade": {"value": "L2", "reason": ""}},
        {"grade": {"value": "L2", "reason": "가" * 301}},
        {"grade": {"value": "L2"}},
        {"grade": {"reason": "이유"}},
        {"grade": {"value": "L2", "reason": "이유", "extra": 1}},
        {"modify": []},
        {"modify": "src/a.py"},
        {"modify": ["src/a.py"] * 21},
        {"modify": [1]},
        {"modify": [""]},
        {"modify": ["a" * 301]},
        {"read": ["x"] * 21},
        {"read": [""]},
        {"read": "src/**"},
        {"read": [None]},
        {"interfaces": ["x"] * 21},
        {"interfaces": ["a" * 301]},
        {"interfaces": [{"name": "f"}]},
        {"done": []},
        {"done": ["x"] * 11},
        {"done": ["a" * 301]},
        {"done": "완료"},
        {"verify": ""},
        {"verify": "a" * 301},
        {"verify": ["pytest"]},
        {"depends_on": ["m"] * 11},
        {"depends_on": "m-explore"},
        {"depends_on": [1]},
        {"depends_on": ["Bad Id"]},
        {"depends_on": [""]},
        {"depends_on": ["a/b"]},
        {"depends_on": ["a" * 65]},
        {"depends_on": ["m.lock"]},
    ],
)
def test_a_draft_with_a_bad_value_is_invalid(root: Path, changes: dict) -> None:
    with pytest.raises(ValueError):
        check(with_draft(**changes), root, ExploreForm.TASK)


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_x.py",
        "tests",
        "tests/",
        "tests/**",
        "tests/review_pr/test_explore.py",
        "/src/rota/explore.py",
        "src/../tests/x.py",
        "./src/a.py",
        "src//a.py",
        "src/a.py/",
        "src/./a.py",
        "..",
    ],
)
def test_a_draft_modify_path_under_tests_or_not_relative_is_invalid(
    root: Path, path: str
) -> None:
    with pytest.raises(ValueError):
        check(with_draft(modify=["src/rota/explore.py", path]), root, ExploreForm.TASK)


@pytest.mark.parametrize(
    "path",
    [
        "src/tests/a.py",
        "tests_helper.py",
        "testsuite/a.py",
        "src/rota/new_module.py",
        "src/rota/lanes/**",
        "docs/가이드.md",
    ],
)
def test_a_draft_modify_path_elsewhere_is_valid(root: Path, path: str) -> None:
    value = with_draft(modify=[path])
    assert check(value, root, ExploreForm.TASK) == value


def test_draft_length_limits_are_inclusive(root: Path) -> None:
    value = with_draft(
        purpose="가" * 600,
        grade={"value": "L3R", "reason": "가" * 300},
        modify=["a" * 300] + ["src/a.py"] * 19,
        read=["b" * 300] * 20,
        interfaces=["c" * 300] * 20,
        done=["가" * 300] * 10,
        verify="d" * 300,
        depends_on=["a" + "b" * 63] + ["m"] * 9,
    )
    assert check(value, root, ExploreForm.TASK) == value


@pytest.mark.parametrize("grade", ["L1", "L2", "L3", "L3R"])
def test_every_grade_is_accepted(root: Path, grade: str) -> None:
    value = with_draft(grade={"value": grade, "reason": "이유"})
    assert check(value, root, ExploreForm.TASK) == value


def test_a_draft_claim_is_still_checked(root: Path) -> None:
    value = task_answer(claims=[claim("src/missing.py", 1)])
    with pytest.raises(ValueError):
        check(value, root, ExploreForm.TASK)
    value = task_answer(claims=[claim("src/app.py", 4)])
    with pytest.raises(ValueError):
        check(value, root, ExploreForm.TASK)


def test_draft_modify_paths_need_not_exist(root: Path) -> None:
    value = with_draft(modify=["src/does_not_exist.py"])
    assert check(value, root, ExploreForm.TASK) == value


# Investigation fields


INVESTIGATION_KEYS = [
    "task_id",
    "failure",
    "reproduce",
    "minimal_case",
    "causes",
    "decisions",
]


@pytest.mark.parametrize("missing", INVESTIGATION_KEYS)
def test_an_investigation_missing_a_field_is_invalid(root: Path, missing: str) -> None:
    with pytest.raises(ValueError):
        check(without_investigation_key(missing), root, ExploreForm.INVESTIGATE)


def test_an_investigation_with_an_extra_field_is_invalid(root: Path) -> None:
    with pytest.raises(ValueError):
        check(with_investigation(fix="패치"), root, ExploreForm.INVESTIGATE)


@pytest.mark.parametrize(
    "changes",
    [
        {"task_id": ""},
        {"task_id": "Bad Id"},
        {"task_id": "a/b"},
        {"task_id": 1},
        {"task_id": "a" * 65},
        {"task_id": "a..b"},
        {"failure": ""},
        {"failure": "가" * 601},
        {"reproduce": []},
        {"reproduce": ["x"] * 11},
        {"reproduce": [""]},
        {"reproduce": ["a" * 301]},
        {"reproduce": "pytest"},
        {"minimal_case": ""},
        {"minimal_case": "가" * 1201},
        {"minimal_case": ["x"]},
        {"causes": []},
        {"causes": [claim()] * 11},
        {"causes": "원인"},
        {"causes": ["원인"]},
        {"causes": [claim(method="guess")]},
        {"causes": [claim(statement="")]},
        {"causes": [claim(line=0)]},
        {"causes": [claim(line=True)]},
        {"causes": [claim(line=1.0)]},
        {"causes": [claim(extra=1)]},
        {"causes": [{"statement": "x", "path": "src/app.py", "line": 1}]},
        {"decisions": ["x"] * 11},
        {"decisions": [""]},
        {"decisions": ["a" * 301]},
        {"decisions": "결정"},
    ],
)
def test_an_investigation_with_a_bad_value_is_invalid(
    root: Path, changes: dict
) -> None:
    with pytest.raises(ValueError):
        check(with_investigation(**changes), root, ExploreForm.INVESTIGATE)


@pytest.mark.parametrize(
    "cause",
    [
        claim("src/missing.py", 1),
        claim("src/app.py", 4),
        claim("/etc/hosts", 1),
        claim("../outside.txt", 1),
        claim("src", 1),
    ],
)
def test_a_cause_is_checked_like_a_claim(
    root: Path, tmp_path: Path, cause: dict
) -> None:
    write(tmp_path / "outside.txt", "x\n")
    with pytest.raises(ValueError):
        check(with_investigation(causes=[cause]), root, ExploreForm.INVESTIGATE)


def test_one_bad_cause_makes_the_investigation_invalid(root: Path) -> None:
    value = with_investigation(causes=[claim(), claim("src/app.py", 9)])
    with pytest.raises(ValueError):
        check(value, root, ExploreForm.INVESTIGATE)


def test_investigation_length_limits_are_inclusive(root: Path) -> None:
    value = with_investigation(
        task_id="a" + "b" * 63,
        failure="가" * 600,
        reproduce=["a" * 300] * 10,
        minimal_case="가" * 1200,
        causes=[claim("src/app.py", 3, statement="가" * 600)] * 10,
        decisions=["가" * 300] * 10,
    )
    assert check(value, root, ExploreForm.INVESTIGATE) == value


def test_an_investigation_claim_is_still_checked(root: Path) -> None:
    value = investigate_answer(claims=[claim("src/app.py", 4)])
    with pytest.raises(ValueError):
        check(value, root, ExploreForm.INVESTIGATE)


@pytest.mark.parametrize(
    ("form", "value"),
    [
        (ExploreForm.TASK, task_answer(unresolved=[""])),
        (ExploreForm.TASK, task_answer(unresolved=["x"] * 21)),
        (ExploreForm.TASK, task_answer(claims=[claim()] * 41)),
        (ExploreForm.INVESTIGATE, investigate_answer(unresolved=["a" * 301])),
        (ExploreForm.INVESTIGATE, investigate_answer(claims="x")),
    ],
)
def test_the_shared_lists_keep_their_limits(
    root: Path, form: ExploreForm, value: dict
) -> None:
    with pytest.raises(ValueError):
        check(value, root, form)


def test_a_deeply_nested_form_answer_is_invalid(root: Path) -> None:
    nested = "[" * 100_000 + "]" * 100_000
    text = json.dumps(task_answer())[:-1] + ', "x": ' + nested + "}"
    with pytest.raises(ValueError):
        check(text, root, ExploreForm.TASK)


def test_checking_does_not_change_the_input(root: Path) -> None:
    value = investigate_answer()
    before = copy.deepcopy(value)
    check(value, root, ExploreForm.INVESTIGATE)
    assert value == before


# Runs


def run_form(
    repo: Path,
    paths: TargetPaths,
    home: Path,
    tmp_path: Path,
    value: object,
    form: ExploreForm,
) -> ExploreRun:
    path = tmp_path / "answer.json"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    path.write_text(text, encoding="utf-8")
    return run_explore(
        question_file(paths),
        model=EXPLORE_MODEL,
        dir_arg=None,
        target=make_target(repo),
        config=make_config(),
        paths=paths,
        environ=make_env(home, "explore_answer", ROTA_FAKE_ANSWER_FILE=str(path)),
        form=form,
    )


@pytest.mark.parametrize(
    ("form", "value", "claims", "unresolved"),
    [
        (ExploreForm.TASK, task_answer(), 1, 0),
        (ExploreForm.INVESTIGATE, investigate_answer(), 1, 1),
    ],
)
def test_a_valid_form_answer_is_saved(
    repo: Path,
    paths: TargetPaths,
    home: Path,
    tmp_path: Path,
    form: ExploreForm,
    value: dict,
    claims: int,
    unresolved: int,
) -> None:
    write(repo / "src" / "app.py", "one\ntwo\nthree\n")
    result = run_form(repo, paths, home, tmp_path, value, form)
    assert result == ExploreRun(
        explore_id=EID,
        form=form,
        outcome=ExploreOutcome.SAVED,
        exit_code=0,
        answer_path=explore_root(paths) / f"{EID}.json",
        log_path=paths.logs / "explore" / f"{EID}.1.log",
        claims=claims,
        unresolved=unresolved,
        proxy_denials=0,
    )
    saved = json.loads(result.answer_path.read_text(encoding="utf-8"))
    assert saved == value


@pytest.mark.parametrize(
    ("form", "value"),
    [
        (ExploreForm.TASK, answer()),
        (ExploreForm.INVESTIGATE, task_answer()),
        (ExploreForm.ANSWER, investigate_answer()),
    ],
)
def test_a_run_whose_answer_has_another_form_saves_nothing(
    repo: Path,
    paths: TargetPaths,
    home: Path,
    tmp_path: Path,
    form: ExploreForm,
    value: dict,
) -> None:
    write(repo / "src" / "app.py", "one\ntwo\nthree\n")
    result = run_form(repo, paths, home, tmp_path, value, form)
    assert (result.outcome, result.form) == (ExploreOutcome.INVALID, form)
    assert (result.claims, result.unresolved) == (0, 0)
    assert not result.answer_path.exists()


@pytest.mark.parametrize("form", list(ExploreForm))
def test_the_agent_gets_the_prompt_of_the_form(
    repo: Path, paths: TargetPaths, home: Path, tmp_path: Path, form: ExploreForm
) -> None:
    args_file = tmp_path / "args.json"
    result = run_explore(
        question_file(paths),
        model=EXPLORE_MODEL,
        dir_arg=None,
        target=make_target(repo),
        config=make_config(),
        paths=paths,
        environ=make_env(home, "review_args", ROTA_FAKE_ARGS_FILE=str(args_file)),
        form=form,
    )
    seen = json.loads(args_file.read_text(encoding="utf-8"))
    assert seen["stdin"] == explore_prompt(EID, QUESTION, form)
    assert result.form is form


def test_run_explore_defaults_to_the_answer_form(
    repo: Path, paths: TargetPaths, home: Path, tmp_path: Path
) -> None:
    write(repo / "src" / "app.py", "one\ntwo\nthree\n")
    path = tmp_path / "answer.json"
    path.write_text(json.dumps(answer()), encoding="utf-8")
    result = run_explore(
        question_file(paths),
        model=EXPLORE_MODEL,
        dir_arg=None,
        target=make_target(repo),
        config=make_config(),
        paths=paths,
        environ=make_env(home, "explore_answer", ROTA_FAKE_ANSWER_FILE=str(path)),
    )
    assert (result.outcome, result.form) == (ExploreOutcome.SAVED, ExploreForm.ANSWER)
