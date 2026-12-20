"""Guard exception for Codex measurement homes (ADR 0060 step 1)."""

import json
import random

import pytest

from rota.guard import Verdict, handle, judge

HOME = "/Users/someone"
CODEX_REASON = "Codex 직접 실행은 차단합니다. rota를 사용하세요."
CODEX_DENY = Verdict("deny", CODEX_REASON)

GOOD_HOMES = [
    "~/.rota/codex-measure/a",
    "$HOME/.rota/codex-measure/m1",
    "${HOME}/.rota/codex-measure/x/y",
    HOME + "/.rota/codex-measure/b-1.2_c",
    "~/.rota/codex-measure/.hidden",
    "~/.rota/codex-measure/a..b",
]

BAD_HOMES = [
    "",
    "~/.rota/codex-measure",
    "~/.rota/codex-measure/",
    "~/.rota/codex-measure/a/",
    "~/.rota/codex-measure//a",
    "~/.rota/codex-measure/..",
    "~/.rota/codex-measure/a/../b",
    "~/.rota/codex-measure/.",
    "~/.rota/codex-measure/a/./b",
    "~/.codex",
    "~/.rota/codex-measure-x/a",
    "~/.rota/codex-measurement/a",
    "/tmp/.rota/codex-measure/a",
    "~/.rota/codex-measure/a*",
    "~/.rota/codex-measure/a?",
    "~/.rota/codex-measure/$X",
    "~/.rota/codex-measure/a:b",
    "~root/.rota/codex-measure/a",
    "/Users/other/.rota/codex-measure/a",
    "$HOMEX/.rota/codex-measure/a",
    "x~/.rota/codex-measure/a",
    # command substitutions; the guard sees a placeholder in their place
    "~/.rota/codex-measure/$(echo x)",
    "~/.rota/codex-measure/`echo x`",
    "~/.rota/codex-measure/a$(echo b)",
    "~/.rota/codex-measure/a/$(echo ../../.codex)",
    "~/.rota/codex-measure/$(echo ../../.codex)",
    "~/.rota/codex-measure/__rota_substitution__",
]

ALLOW = [
    "CODEX_HOME=~/.rota/codex-measure/a codex --version",
    "CODEX_HOME=~/.rota/codex-measure/m1 codex exec 'say hi'",
    "CODEX_HOME=$HOME/.rota/codex-measure/m1 codex",
    'CODEX_HOME="$HOME/.rota/codex-measure/m1" codex exec x',
    "CODEX_HOME=${HOME}/.rota/codex-measure/m1/sub codex",
    f"CODEX_HOME={HOME}/.rota/codex-measure/m1 codex",
    f"CODEX_HOME={HOME}/.rota/codex-measure/m1 /opt/bin/codex --version",
    "FOO=1 CODEX_HOME=~/.rota/codex-measure/a codex",
    "CODEX_HOME=~/.rota/codex-measure/a FOO=1 codex",
    "CODEX_HOME=~/.rota/codex-measure/a CODEX_HOME=~/.rota/codex-measure/b codex",
    "cd /tmp && CODEX_HOME=~/.rota/codex-measure/a codex exec x",
    "true; CODEX_HOME=~/.rota/codex-measure/a codex",
    "echo hi | CODEX_HOME=~/.rota/codex-measure/a codex exec -",
    "(CODEX_HOME=~/.rota/codex-measure/a codex)",
    "bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex exec x'",
    "CODEX_HOME=~/.rota/codex-measure/a codex; "
    "CODEX_HOME=~/.rota/codex-measure/b codex",
]

DENY = [
    # no measurement home
    "codex exec x",
    "FOO=1 codex exec",
    "CODEX_HOME=~/.codex codex",
    "CODEX_HOME= codex",
    # one assignment out of the measurement home
    "CODEX_HOME=~/.rota/codex-measure/a CODEX_HOME=~/.codex codex",
    "CODEX_HOME=~/.codex CODEX_HOME=~/.rota/codex-measure/a codex",
    # through a wrapper or mise exec
    "env CODEX_HOME=~/.rota/codex-measure/a codex",
    "env -i CODEX_HOME=~/.rota/codex-measure/a codex exec",
    "CODEX_HOME=~/.rota/codex-measure/a env codex",
    "CODEX_HOME=~/.rota/codex-measure/a command codex",
    "CODEX_HOME=~/.rota/codex-measure/a exec codex",
    "CODEX_HOME=~/.rota/codex-measure/a nohup codex",
    "CODEX_HOME=~/.rota/codex-measure/a time codex",
    "CODEX_HOME=~/.rota/codex-measure/a sudo codex",
    "sudo CODEX_HOME=~/.rota/codex-measure/a codex",
    "sudo -s CODEX_HOME=~/.rota/codex-measure/a codex",
    "nohup CODEX_HOME=~/.rota/codex-measure/a codex",
    "mise exec -- CODEX_HOME=~/.rota/codex-measure/a codex",
    "CODEX_HOME=~/.rota/codex-measure/a mise exec -- codex",
    # a command substitution inside the value, also in double quotes
    'CODEX_HOME="$HOME/.rota/codex-measure/$(echo x)" codex',
    'CODEX_HOME="~/.rota/codex-measure/`echo x`" codex',
    "bash -c 'CODEX_HOME=~/.rota/codex-measure/$(echo ../../.codex) codex'",
    # a second codex without the home
    "CODEX_HOME=~/.rota/codex-measure/a codex; codex exec",
    "CODEX_HOME=~/.rota/codex-measure/a codex && $(codex exec)",
]

OTHER_DENY = [
    # other denials are unchanged by the exception
    "CODEX_HOME=~/.rota/codex-measure/a codex && git push -f origin x",
    "CODEX_HOME=~/.rota/codex-measure/a claude -p x",
    "CODEX_HOME=~/.rota/codex-measure/a gh pr merge 3",
    'CODEX_HOME=~/.rota/codex-measure/a codex exec "$(cat ~/.rota/secrets/x)"',
    "CODEX_HOME=~/.rota/codex-measure/a codex exec ~/.rota/secrets/x",
    "CODEX_HOME=~/.rota/secrets/a codex",
]


@pytest.mark.parametrize("command", ALLOW)
def test_measurement_home_allows_codex(command: str) -> None:
    assert judge(command, home=HOME) == Verdict("allow"), command


@pytest.mark.parametrize("command", DENY)
def test_codex_outside_the_exception_is_denied(command: str) -> None:
    assert judge(command, home=HOME) == CODEX_DENY, command


@pytest.mark.parametrize("command", OTHER_DENY)
def test_other_denials_still_apply(command: str) -> None:
    verdict = judge(command, home=HOME)
    assert verdict.decision == "deny", command
    assert verdict.reason


@pytest.mark.parametrize("value", GOOD_HOMES)
def test_each_good_home_is_allowed(value: str) -> None:
    assert judge(f"CODEX_HOME={value} codex exec x", home=HOME) == Verdict("allow")


@pytest.mark.parametrize("value", BAD_HOMES)
def test_each_bad_home_is_denied(value: str) -> None:
    assert judge(f"CODEX_HOME={value} codex exec x", home=HOME) == CODEX_DENY


def test_expanded_home_form_needs_home() -> None:
    command = f"CODEX_HOME={HOME}/.rota/codex-measure/a codex"
    assert judge(command, home=None) == CODEX_DENY
    assert judge(command, home=HOME) == Verdict("allow")
    assert judge(command, home=HOME + "/") == Verdict("allow")
    assert judge(command, home="/Users/other") == CODEX_DENY


@pytest.mark.parametrize(
    "value",
    [
        "~/.rota/codex-measure/a",
        "$HOME/.rota/codex-measure/a",
        "${HOME}/.rota/codex-measure/a",
    ],
)
def test_symbolic_home_forms_do_not_need_home(value: str) -> None:
    assert judge(f"CODEX_HOME={value} codex", home=None) == Verdict("allow")


def payload(command: str) -> str:
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})


def test_handle_passes_a_measurement_run_without_output() -> None:
    command = f"CODEX_HOME={HOME}/.rota/codex-measure/a codex exec x"
    assert handle(payload(command), {"HOME": HOME}) == ""


def test_handle_denies_the_expanded_form_without_home() -> None:
    command = f"CODEX_HOME={HOME}/.rota/codex-measure/a codex exec x"
    text = handle(payload(command), {})
    decision = json.loads(text)["hookSpecificOutput"]["permissionDecision"]
    assert decision == "deny"


# Generated combinations. The expected verdict follows the rule in the spec:
# allow only at top level, with at least one CODEX_HOME assignment, every one of
# them a good home.
_TOP_LEVEL = ["{}", "cd /x && {}", "true; {}", "echo hi | {}", "bash -c '{}'"]
_WRAPPED = [
    "env {}",
    "env -i {}",
    "command {}",
    "exec {}",
    "nohup {}",
    "time {}",
    "sudo {}",
    "sudo -s {}",
    "mise exec -- {}",
]
_QUOTE_SAFE_BAD = [value for value in BAD_HOMES if "'" not in value]


def _case(rng: random.Random) -> tuple[str, bool]:
    homes = [
        (rng.choice(GOOD_HOMES), True)
        if rng.random() < 0.6
        else (rng.choice(_QUOTE_SAFE_BAD), False)
        for _ in range(rng.randint(0, 2))
    ]
    words = [f"CODEX_HOME={value}" for value, _ in homes]
    if rng.random() < 0.5:
        words.insert(rng.randint(0, len(words)), "FOO=1")
    words.append(rng.choice(["codex", "/opt/bin/codex"]))
    words.append(rng.choice(["exec x", "--version", ""]))
    inner = " ".join(word for word in words if word)
    top_level = rng.random() < 0.6
    shape = rng.choice(_TOP_LEVEL if top_level else _WRAPPED)
    allowed = top_level and bool(homes) and all(good for _, good in homes)
    return shape.format(inner), allowed


def test_generated_commands_follow_the_rule() -> None:
    rng = random.Random(20261220)
    allowed_count = 0
    for _ in range(3000):
        command, allowed = _case(rng)
        expected = Verdict("allow") if allowed else CODEX_DENY
        assert judge(command, home=HOME) == expected, command
        allowed_count += allowed
    assert 300 < allowed_count < 2700


NESTED_DENY = [
    # a wrapper or mise around a shell that runs the measurement form (#999 review P2)
    "env bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "env -i bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex exec x'",
    "sudo bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "nohup bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "time bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "command bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "exec bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "mise exec -- bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "mise x -- bash -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "mise x -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "mise exec -c 'CODEX_HOME=~/.rota/codex-measure/a codex'",
    "env env CODEX_HOME=~/.rota/codex-measure/a codex",
    "env nohup CODEX_HOME=~/.rota/codex-measure/a codex",
    "bash -c 'env CODEX_HOME=~/.rota/codex-measure/a codex'",
    "bash -c 'mise exec -- bash -c \"CODEX_HOME=~/.rota/codex-measure/a codex\"'",
    "env bash -c 'bash -c \"CODEX_HOME=~/.rota/codex-measure/a codex\"'",
]


@pytest.mark.parametrize("command", NESTED_DENY)
def test_nested_wrappers_stay_denied(command: str) -> None:
    assert judge(command, home=HOME).decision == "deny", command
