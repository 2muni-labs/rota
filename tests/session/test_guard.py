import ast
import json
from pathlib import Path

import pytest

from rota import guard
from rota.guard import Verdict, handle, judge

HOME = "/Users/someone"

DENY = [
    # codex, any form
    "codex exec x",
    "/opt/bin/codex --version",
    "FOO=1 codex exec",
    "env -i FOO=1 codex exec",
    "command codex",
    "exec codex",
    "nohup codex exec &",
    "time codex exec",
    "sudo codex",
    "cd /tmp && codex exec",
    "true; codex exec",
    "false || codex exec",
    "echo hi | codex exec -",
    "(codex exec)",
    "echo ok\ncodex exec",
    'echo "$(codex exec)"',
    "echo `codex exec`",
    "bash -c 'codex exec'",
    'sh -lc "codex exec"',
    "zsh -ec 'cd x && codex'",
    # claude print mode
    "claude -p hello",
    "claude --print hello",
    "/Users/someone/.local/bin/claude --model m -p x",
    # force pushes
    "git push --force origin task/x",
    "git push -f origin task/x",
    "git push -uf origin task/x",
    "git push -fu origin task/x",
    "git push --force-with-lease origin task/x",
    "git push --force-with-lease=task/x:abc origin task/x",
    "git push --force-if-includes origin task/x",
    "git push origin +task/x",
    "git push origin +HEAD:main",
    "git -C /repo push --force origin x",
    "git -c core.x=y push -f origin x",
    "git --no-pager push --force origin x",
    # merges
    "gh pr merge 5",
    "GH_TOKEN=$(~/.rota/bin/ghapp-token.sh) gh pr merge 5 --merge",
    "gh pr merge --squash 5",
    "gh api repos/o/r/pulls/5/merge -X PUT",
    "gh api /repos/o/r/pulls/5/merge -X PUT",
    "gh api -X PUT repos/o/r/pulls/12/merge",
    "gh api --method PUT 'repos/{owner}/{repo}/pulls/5/merge'",
    "gh api https://api.github.com/repos/o/r/pulls/5/merge",
    "gh api repos/o/r/pulls/5/merge?x=1",
    # secrets
    "cat ~/.rota/secrets/key.pem",
    "cat ~/.rota/secrets",
    "ls $HOME/.rota/secrets/",
    'cat "${HOME}/.rota/secrets/app.pem"',
    "cat /Users/someone/.rota/secrets/app.pem",
    "cp x ~/.rota/secrets/y",
    "openssl x -in ~/.rota/secrets/a.pem",
    # a mention in an argument is denied on purpose (#397)
    "echo 'keys live in ~/.rota/secrets'",
    "git commit -m 'document ~/.rota/secrets/key.pem'",
    # options with values before the rule (position independent)
    "gh -R o/r pr merge 3",
    "gh --repo o/r pr merge 3",
    "gh pr -R o/r merge 3",
    "gh -R o/r api repos/o/r/pulls/3/merge -X PUT",
    "gh --hostname h api repos/o/r/pulls/3/merge",
    "git --git-dir x push -f origin y",
    "git --work-tree w --git-dir x push --force origin y",
    "git push origin y --force",
    "git push origin y -f",
    "git -C /repo push origin +y",
    "env -u X codex exec",
    "sudo -u bob codex",
    "time -p codex exec",
    # substitutions inside unquoted heredoc bodies
    "cat <<EOF\n$(codex exec)\nEOF",
    "cat <<EOF\nx `codex exec` y\nEOF",
    "cat <<-EOF\n\t$(git push -f origin x)\n\tEOF",
    "cat <<EOF\nit's $(gh pr merge 3)\nEOF",
    "cat <<EOF\n$(codex exec\nEOF",
    # unquoted delimiters inside a quoted substitution: the body runs $(...)
    'git commit -m "$(cat <<EOF\nmsg $(codex exec)\nEOF\n)"',
    'git commit -m "$(cat <<EOF\nmsg `codex exec`\nEOF\n)"',
    'gh pr create --body "$(cat <<EOF\n$(gh pr merge 3)\nEOF\n)"',
    # commands after a heredoc inside a substitution are still judged
    "git commit -m \"$(cat <<'EOF'\nmsg\nEOF\n)\"; codex exec",
    # a heredoc operator inside quotes is not a heredoc
    'echo "a <<EOF b"\ncodex exec',
    "echo 'a <<EOF b'\ncodex exec",
    # substitutions outside single quotes still run
    'echo "$(codex exec y)"',
    'echo "`codex exec`"',
    "echo 'a' \"$(codex exec)\"",
    "echo 'x'$(codex exec)'y'",
    'echo "it\'s $(codex exec)"',
    "cat <<EOF\n'$(codex exec)'\nEOF",
    # wrappers with their own options
    "nohup -- codex exec",
    "command -p codex",
    "exec -a name codex",
    # unparsable
    "echo 'unterminated",
    'echo "unterminated',
]

ALLOW = [
    "ls -la",
    "grep -rn codex src",
    'echo "gh pr merge"',
    "echo codex",
    "git push -u origin task/x",
    "git push origin task/x",
    "git -C /repo status",
    "git log --format=%H -1",
    "rota run x",
    "rota status",
    "rota dispatch m13-x",
    "claude --version",
    "claude",
    "gh pr create --title x --body-file -",
    "gh pr view 5",
    "gh api repos/o/r/pulls/5",
    "gh api repos/o/r/pulls/5/reviews",
    "gh api repos/o/r/pulls/5/merged",
    "cat ~/.rota/secretsx",
    # prose in a heredoc body is no argument (#397)
    "cat <<'EOF'\nkeys live in ~/.rota/secrets\nEOF",
    "cat <<EOF\nkeys live in ~/.rota/secrets\nEOF",
    "ls ~/.rota/rota/tasks",
    "cat ~/.rota/config",
    "git commit -m 'codex; gh pr merge'",
    "python -c 'print(1)'",
    "",
    "GH_TOKEN=$(~/.rota/bin/ghapp-token.sh) gh pr create --title x --body-file -",
    "GH_TOKEN=$(~/.rota/bin/ghapp-token.sh) gh api repos/o/r/pulls/5",
    (
        "git commit -q -F - <<'EOF'\nDon't run codex exec here\n"
        "codex exec\ngh pr merge 5\nEOF"
    ),
    (
        "gh pr create --body-file - <<EOF\n"
        "main's rule: git push --force is banned\nEOF\necho done"
    ),
    'cat <<-"END"\n\tit\'s fine\n\tEND\nls',
    "cat <<< 'codex'",
    "cat <<'EOF'\n$(codex exec)\nEOF",
    'cat <<"EOF"\n`codex exec`\nEOF',
    "cat <<EOF\nrun codex exec, then gh pr merge 3\nEOF",
    "cat <<EOF\nit's $(date) now\nEOF",
    "gh pr view 3 -R o/r",
    "gh -R o/r pr list",
    "gh -R o/r issue view 3",
    "git -C /repo log --format=%H",
    "git --git-dir x push origin y",
    "env -u X ls",
    "sudo -u bob ls",
    # the commit and PR body forms the main agent uses every day
    "git commit -m \"$(cat <<'EOF'\nIt's a message (#1)\nEOF\n)\"",
    (
        "git commit -m \"$(cat <<'EOF'\nFix x\n\ncodex is mentioned\n"
        'gh pr merge 3\ngit push --force\nEOF\n)"'
    ),
    (
        "gh pr create --title t --body \"$(cat <<'EOF'\n## Summary\n"
        "- main's rule (#75)\nEOF\n)\""
    ),
    'git commit -m "$(cat <<EOF\nIt\'s $(date) (#1)\nEOF\n)"',
    # a quoted delimiter makes the body plain text, even $(...) and backticks
    "cat <<'EOF'\n`codex exec`\nit's (x\nEOF",
    'cat <<"EOF"\n$(gh pr merge 3)\nEOF',
    # inside single quotes, $( and backticks are plain text
    "echo 'it`s'",
    "grep 'x$(codex exec y)' f",
    "grep -v 'a\\|(`/Users' f",
    "grep -nE 'git diff|`rota prepare <|results/<id>' docs/x.md",
    "echo '$('",
    "echo 'a`codex exec`b'",
    "echo \"$(echo 'it`s')\"",
    "cat <<EOF\nit's `date`\nEOF",
]


@pytest.mark.parametrize("command", DENY)
def test_deny(command: str) -> None:
    verdict = judge(command, home=HOME)
    assert verdict.decision == "deny", command
    assert verdict.reason


@pytest.mark.parametrize("command", ALLOW)
def test_allow(command: str) -> None:
    assert judge(command, home=HOME) == Verdict("allow"), command


@pytest.mark.parametrize(
    "command",
    [
        "rota resume m13-x",
        "rota resume m13-x --keep",
        "cd /x && rota resume a",
        # ask passes through wrappers
        "env rota resume 3",
        "env FOO=1 rota resume 3",
        "exec rota resume 3",
        "nohup rota resume 3",
        "command rota resume 3",
        "env rota resume 3; ls",
    ],
)
def test_ask_for_resume(command: str) -> None:
    verdict = judge(command, home=HOME)
    assert verdict.decision == "ask"
    assert verdict.reason


RESUME_REASON = "작업을 재개하려면 사용자 확인이 필요합니다."
KILL_REASON = "작업을 중단하려면 사용자 확인이 필요합니다."


@pytest.mark.parametrize(
    "command",
    [
        "rota kill m13-x",
        "rota kill m13-x; ls",
        "cd /x && rota kill a",
        "~/.local/bin/rota kill a",
        # ask passes through wrappers
        "env rota kill 3",
        "env FOO=1 rota kill 3",
        "env -u GH_TOKEN rota kill 3",
        "exec rota kill 3",
        "nohup rota kill 3",
        "command rota kill 3",
        "time rota kill 3",
        "sudo rota kill 3",
        "sudo -u bob rota kill 3",
        "bash -c 'rota kill 3'",
    ],
)
def test_ask_for_kill(command: str) -> None:
    assert judge(command, home=HOME) == Verdict("ask", KILL_REASON), command


def test_kill_and_resume_give_different_reasons() -> None:
    assert judge("rota resume a", home=HOME) == Verdict("ask", RESUME_REASON)
    assert judge("rota kill a", home=HOME) == Verdict("ask", KILL_REASON)


@pytest.mark.parametrize(
    "command",
    [
        "rota status",
        "rota status --human",
        "rota next",
        "rota watch --once",
        "rota run a",
        "rota review a --by codex",
        "rota review save a",
        "rota close a",
        "kill 123",
        "kill -9 123",
        "pkill -f rota",
        "echo rota kill a",
        "grep -n 'rota kill' docs/x.md",
    ],
)
def test_other_rota_commands_and_shell_kill_are_allowed(command: str) -> None:
    assert judge(command, home=HOME) == Verdict("allow"), command


@pytest.mark.parametrize(
    "command",
    [
        "rota kill a; codex exec",
        "env rota kill 3 && git push -f origin x",
    ],
)
def test_deny_wins_over_the_kill_ask(command: str) -> None:
    assert judge(command, home=HOME).decision == "deny"


def test_handle_asks_for_kill() -> None:
    inner = output(handle(payload("rota kill a"), {"HOME": HOME}))
    assert inner["permissionDecision"] == "ask"
    assert inner["permissionDecisionReason"] == KILL_REASON


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF'\nit's text\nEOF\ncodex exec",
        "cat <<EOF\nx\nEOF\ngit push -f origin x",
        "cat <<EOF; codex exec\nbody\nEOF",
    ],
)
def test_commands_after_a_heredoc_are_judged(command: str) -> None:
    assert judge(command, home=HOME).decision == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "rota resume a; codex exec",
        "env rota resume 3 && nohup codex exec",
        "command rota resume 3 | exec codex",
    ],
)
def test_deny_wins_over_ask(command: str) -> None:
    assert judge(command, home=HOME).decision == "deny"


def test_home_form_needs_home() -> None:
    assert judge("cat /Users/someone/.rota/secrets/a", home=None).decision == "allow"
    assert judge("cat ~/.rota/secrets/a", home=None).decision == "deny"


# handle


def payload(command: object, tool: str = "Bash") -> str:
    return json.dumps({"tool_name": tool, "tool_input": {"command": command}})


def output(text: str) -> dict[str, object]:
    value = json.loads(text)
    inner = value["hookSpecificOutput"]
    assert inner["hookEventName"] == "PreToolUse"
    assert inner["permissionDecisionReason"]
    return inner


def test_handle_allows_with_no_output() -> None:
    assert handle(payload("ls"), {"HOME": HOME}) == ""


def test_handle_denies() -> None:
    text = handle(payload("codex exec"), {"HOME": HOME})
    assert "\n" not in text.strip()
    assert output(text)["permissionDecision"] == "deny"


def test_handle_asks() -> None:
    assert (
        output(handle(payload("rota resume a"), {"HOME": HOME}))["permissionDecision"]
        == "ask"
    )


@pytest.mark.parametrize("command", ALLOW)
def test_handle_passes_allowed_commands_without_output(command: str) -> None:
    assert handle(payload(command), {"HOME": HOME}) == ""


@pytest.mark.parametrize("command", DENY)
def test_handle_denies_every_deny_case_and_never_allows(command: str) -> None:
    text = handle(payload(command), {"HOME": HOME})
    assert output(text)["permissionDecision"] == "deny"
    assert '"allow"' not in text


def test_handle_passes_home_from_environ() -> None:
    text = handle(payload("cat /Users/someone/.rota/secrets/a"), {"HOME": HOME})
    assert output(text)["permissionDecision"] == "deny"


def test_handle_ignores_other_tools() -> None:
    assert handle(payload("codex", tool="Read"), {"HOME": HOME}) == ""


@pytest.mark.parametrize("tool", ["Read", "Edit", "bash", "mcp__x__run"])
def test_handle_passes_a_named_tool_other_than_bash(tool: str) -> None:
    assert handle(payload("codex exec", tool=tool), {"HOME": HOME}) == ""


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        '"Bash"',
        json.dumps({"tool_name": "Bash"}),
        json.dumps({"tool_name": "Bash", "tool_input": "ls"}),
        json.dumps({"tool_name": "Bash", "tool_input": {"command": 5}}),
        json.dumps({"tool_name": "Bash", "tool_input": {}}),
        # the tool name must be present: only a named non-Bash tool passes
        "{}",
        json.dumps({"tool_input": {"command": "codex exec"}}),
        json.dumps({"tool_input": {"command": "ls"}}),
        json.dumps({"tool_name": None, "tool_input": {"command": "ls"}}),
        json.dumps({"tool_name": 5, "tool_input": {"command": "ls"}}),
        json.dumps({"tool_name": "", "tool_input": {"command": "ls"}}),
        json.dumps({"tool_name": ["Bash"], "tool_input": {"command": "ls"}}),
    ],
)
def test_handle_fails_closed_on_bad_input(text: str) -> None:
    assert output(handle(text, {"HOME": HOME}))["permissionDecision"] == "deny"


def test_handle_fails_closed_on_internal_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(command: str, *, home: str | None) -> Verdict:
        raise RuntimeError("boom")

    monkeypatch.setattr(guard, "judge", broken)
    assert output(handle(payload("ls"), {"HOME": HOME}))["permissionDecision"] == "deny"


def test_handle_works_without_home() -> None:
    assert handle(payload("ls"), {}) == ""


def test_handle_ignores_a_broken_rota_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".rota").mkdir(parents=True)
    (home / ".rota" / "config").write_text("not = [valid")
    (home / ".rota" / "state.db").write_text("garbage")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ROTA_HOME", str(home / ".rota"))
    monkeypatch.setenv("ROTA_HUB", str(tmp_path / "missing-hub"))
    environ = {"HOME": str(home), "ROTA_HOME": str(home / ".rota")}
    assert handle(payload("ls"), environ) == ""
    assert output(handle(payload("codex"), environ))["permissionDecision"] == "deny"


def test_guard_imports_no_rota_settings_or_state() -> None:
    source = Path(guard.__file__).read_text()
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    forbidden = {"sqlite3", "tomllib", "rota"}
    assert not {name for name in names if name.split(".")[0] in forbidden}


# m-guard-wrapper: only the first real command after a wrapper is judged, and
# commands that mise exec runs are judged again.

WRAPPER_DENY = [
    # options that take a value are skipped with their value
    "env -C /tmp codex",
    "env --chdir=/tmp codex",
    "env --chdir /tmp codex",
    "env --unset X codex",
    "env -P /bin codex exec",
    "env -iu X codex",
    "env -uX codex",
    "env -- codex",
    "env - codex",
    "sudo -u bob -g staff codex",
    "sudo -ubob codex",
    "sudo --user=bob codex",
    "sudo --user bob codex",
    "sudo -E codex",
    "sudo -D /tmp -T 10 codex",
    "exec -la name codex",
    "exec -c codex",
    # value options found by the deep review of PR #539
    "time -f %e codex exec",
    "time -o /dev/null codex exec",
    "time --format=%e codex exec",
    "time --output /dev/null codex exec",
    "sudo -R /tmp codex",
    "sudo --chroot /tmp codex",
    "sudo --chroot=/tmp codex",
    # getopt_long accepts unique prefixes of long options
    "env --ch /tmp codex exec",
    "sudo --us root codex",
    "time --out /dev/null codex exec",
    "env --ignore-environment codex exec",
    "sudo --preserve-env codex",
    # env -a/--argv0 (coreutils 9.5) and value options missing from the table
    "env -a x codex exec",
    "env -ia x codex",
    "env --argv0 x codex",
    "env --argv0=x codex",
    "sudo -Z x codex",
    "time -Q x codex exec",
    "env -iZx codex",
    # abbreviations of env --split-string split their value too
    "env --sp='codex exec'",
    "env --sp 'codex exec'",
    "env --split-s=codex",
    "env -i --split 'FOO=1 codex exec'",
    "sudo -c default codex",
    "sudo --login-class default codex",
    "sudo -a type codex",
    "sudo --auth-type type codex",
    # env -S splits its value into the command line
    "env -S 'codex exec'",
    "env -S'codex exec'",
    "env -iS 'codex exec'",
    "env --split-string='codex exec'",
    "env --split-string 'claude -p hi'",
    "env -S 'FOO=1 codex'",
    "env -S '-i codex'",
    # wrappers inside wrappers
    "nohup env codex",
    "sudo env -u X codex",
    "time nohup codex exec",
    "env sudo -u bob codex",
    "env bash -c 'codex exec'",
    "env FOO=1 git push -f origin x",
    "sudo gh pr merge 3",
    # mise exec and mise x run what follows --
    "mise exec codex -- codex exec",
    "mise x codex@0.160.0 -- codex",
    "mise exec -- codex",
    "/opt/homebrew/bin/mise exec codex -- /x/codex exec",
    "~/.local/bin/mise x -- codex",
    "mise exec node -- env FOO=1 codex",
    "mise exec gh -- gh pr merge 3",
    "mise exec -- git push --force origin x",
    "mise exec -- claude -p hi",
    "mise exec -- bash -c 'codex exec'",
    "mise -C /tmp exec codex -- codex",
    "env mise exec -- codex",
    "env -i HOME=/h mise x codex -- codex exec",
    "mise exec -c 'codex exec'",
    "mise exec -c'codex exec'",
    "mise exec --command 'codex exec'",
    "mise exec --command='claude -p hi'",
    "mise x node -c 'ls; codex exec'",
]

WRAPPER_ALLOW = [
    # the false positive from 2026-11-16: the last argument is only an argument
    "env -i HOME=/tmp/h mise lock -g codex",
    "env -i HOME=/tmp/h PATH=/usr/bin mise lock --global codex",
    "env -u X ls codex",
    "env FOO=1 grep -rn codex src",
    "env -C codex ls",
    "env --chdir=codex ls",
    "sudo -u bob ls codex",
    "sudo -u codex ls",
    "nohup ls codex",
    "time grep codex f",
    "exec -a codex ls",
    "time -o codex ls",
    "sudo -R codex ls",
    "env --ch /tmp ls",
    "sudo --us root ls",
    "time --out /dev/null ls",
    "env -a x ls",
    "env -i ls",
    "sudo -Z x ls",
    "env --sp 'ls -l'",
    # command -v and -V only look a name up
    "command -v codex",
    "command -V codex",
    "command -pv codex",
    # a wrapper with nothing to run
    "env",
    "env -i",
    "sudo -u bob",
    "nohup",
    "env -S ''",
    # mise without exec runs nothing
    "mise lock -g codex",
    "mise use -g codex@0.169.0",
    "mise install codex@0.169.0",
    "mise ls codex",
    "mise run test -- codex",
    "mise exec node -- node -v",
    "mise exec -- ls codex",
    "mise x node -c 'node -v'",
    "mise exec codex",
]

SELFCHECK_REASON = "에이전트 버전을 바꾸려면 사용자 확인이 필요합니다."


@pytest.mark.parametrize("command", WRAPPER_DENY)
def test_wrapper_and_mise_exec_deny(command: str) -> None:
    verdict = judge(command, home=HOME)
    assert verdict.decision == "deny", command
    assert verdict.reason


@pytest.mark.parametrize("command", WRAPPER_ALLOW)
def test_wrapper_and_mise_allow(command: str) -> None:
    assert judge(command, home=HOME) == Verdict("allow"), command


@pytest.mark.parametrize("command", WRAPPER_DENY)
def test_handle_denies_every_wrapper_deny_case(command: str) -> None:
    assert output(handle(payload(command), {"HOME": HOME}))["permissionDecision"] == (
        "deny"
    )


def test_env_split_string_that_cannot_be_split_is_denied() -> None:
    verdict = judge("env -S 'codex \"exec'", home=HOME)
    assert verdict.decision == "deny"
    assert verdict.reason


def test_mise_command_that_cannot_be_split_is_denied() -> None:
    verdict = judge("mise exec -c 'echo \"x'", home=HOME)
    assert verdict.decision == "deny"
    assert verdict.reason


@pytest.mark.parametrize(
    "command",
    [
        "rota selfcheck --apply",
        "rota selfcheck --apply claude",
        "rota selfcheck --apply=claude",
        "rota selfcheck --rollback claude",
        "rota selfcheck --rollback=codex",
        "~/.local/bin/rota selfcheck --apply",
        "cd /x && rota selfcheck --rollback claude",
        "env rota selfcheck --apply",
        "sudo -u me rota selfcheck --rollback codex",
        "mise exec -- rota selfcheck --apply",
        "bash -c 'rota selfcheck --apply'",
    ],
)
def test_ask_for_selfcheck_switch(command: str) -> None:
    assert judge(command, home=HOME) == Verdict("ask", SELFCHECK_REASON), command


@pytest.mark.parametrize(
    "command",
    [
        "rota selfcheck",
        "rota versions",
        "echo rota selfcheck --apply",
        "grep -n 'selfcheck --apply' docs/x.md",
    ],
)
def test_selfcheck_without_a_switch_is_allowed(command: str) -> None:
    assert judge(command, home=HOME) == Verdict("allow"), command


@pytest.mark.parametrize(
    "command",
    [
        "rota selfcheck --apply; codex exec",
        "mise exec -- rota selfcheck --apply && mise x -- codex",
    ],
)
def test_deny_wins_over_the_selfcheck_ask(command: str) -> None:
    assert judge(command, home=HOME).decision == "deny"


def test_selfcheck_kill_and_resume_give_different_reasons() -> None:
    reasons = {
        judge("rota selfcheck --apply", home=HOME).reason,
        judge("rota kill a", home=HOME).reason,
        judge("rota resume a", home=HOME).reason,
    }
    assert reasons == {SELFCHECK_REASON, KILL_REASON, RESUME_REASON}


def test_handle_asks_for_selfcheck() -> None:
    inner = output(handle(payload("rota selfcheck --apply claude"), {"HOME": HOME}))
    assert inner["permissionDecision"] == "ask"
    assert inner["permissionDecisionReason"] == SELFCHECK_REASON


# The PreToolUse hook does not block when it times out (m14-cli, FL-M6), so the
# wrapper readings must stay linear and a command too complex to judge is denied.

SLOW_LIMIT_SEC = 1.0


@pytest.mark.parametrize(
    "command",
    [
        "env" + " -v" * 40 + " codex exec",
        "env" + " -v" * 2000 + " codex exec",
        "env" + " -Z x" * 200 + " codex exec",
        "env" + " --zz" * 300 + " codex exec",
        "sudo" + " -iZ" * 300 + " codex",
        "env -v " * 300 + "codex exec",
        "env -S '" + "-v " * 300 + "' codex exec",
    ],
)
def test_many_unknown_wrapper_options_are_denied_quickly(command: str) -> None:
    import time

    start = time.monotonic()
    verdict = judge(command, home=HOME)
    assert time.monotonic() - start < SLOW_LIMIT_SEC
    assert verdict.decision == "deny"
    assert verdict.reason


def test_some_unknown_wrapper_options_before_a_harmless_command_are_allowed() -> None:
    assert judge("env" + " -v" * 40 + " ls", home=HOME) == Verdict("allow")


# Whatever the wrapper options, a denied command after them stays denied. The
# options are generated with a fixed seed from the kinds a reading can miss: known
# value options with separate and attached values, long options with `=`,
# abbreviated long options, unknown short and long options with and without a
# value, and bundles that mix them.

_WRAPPER_OPTION_WORDS = {
    "env": [
        ["-i"],
        ["-0"],
        ["-u", "X"],
        ["-uX"],
        ["--unset", "X"],
        ["--unset=X"],
        ["-C", "/tmp"],
        ["--ch", "/tmp"],
        ["-a", "x"],
        ["--argv0=x"],
        ["-Z", "x"],
        ["-iZ", "x"],
        ["--zz", "x"],
        ["--zz"],
        ["-v"],
        ["-S", "-v"],
        ["--sp", "-v"],
        ["--split-s=-i"],
        ["-S", "-S -v"],
        ["--sp=-S -i"],
    ],
    "time": [
        ["-p"],
        ["-v"],
        ["-a"],
        ["-f", "%e"],
        ["-o", "/dev/null"],
        ["--out", "/dev/null"],
        ["--format=%e"],
        ["-Q", "x"],
        ["--zz", "x"],
    ],
    "sudo": [
        ["-E"],
        ["-n"],
        ["-u", "root"],
        ["-uroot"],
        ["--us", "root"],
        ["--user=root"],
        ["-C", "3"],
        ["-Z", "x"],
        ["--zz", "x"],
        ["-nu", "root"],
    ],
    "nohup": [[]],
    "exec": [["-c"], ["-l"], ["-a", "x"], ["-cl"]],
    "command": [["-p"]],
}
_DENIED_TAILS = ["codex exec", "/usr/local/bin/codex exec", "claude -p hi"]


def _generated_wrapper_commands(count: int) -> list[str]:
    import random

    rng = random.Random(539)
    wrappers = sorted(_WRAPPER_OPTION_WORDS)
    commands = []
    for _ in range(count):
        words: list[str] = []
        for _ in range(rng.randint(1, 4)):
            wrapper = rng.choice(wrappers)
            words.append(wrapper)
            for _ in range(rng.randint(0, 5)):
                words.extend(rng.choice(_WRAPPER_OPTION_WORDS[wrapper]))
            # env reads assignments after its options; an option after one is
            # the command env runs.
            if wrapper == "env" and rng.random() < 0.3:
                words.append("FOO=1")
        commands.append(" ".join([*words, rng.choice(_DENIED_TAILS)]))
    return commands


@pytest.mark.parametrize("command", _generated_wrapper_commands(400))
def test_generated_wrapper_options_never_allow_a_denied_command(command: str) -> None:
    verdict = judge(command, home=HOME)
    assert verdict.decision == "deny", command


def test_a_command_over_the_work_limit_is_denied() -> None:
    verdict = judge("env" + " -v" * 30000 + " ls", home=HOME)
    assert verdict.decision == "deny"
    assert verdict.reason


def test_the_work_limit_is_shared_with_nested_shell_commands() -> None:
    part = "ls" + " a" * 12000
    assert judge(part, home=HOME) == Verdict("allow")
    assert judge(f"bash -c '{part}'", home=HOME) == Verdict("allow")
    verdict = judge(f"{part}; bash -c '{part}'", home=HOME)
    assert verdict.decision == "deny"


def test_a_judgment_past_the_time_limit_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks = iter(range(0, 1000, 2))
    monkeypatch.setattr(guard.time, "monotonic", lambda: next(ticks))
    verdict = judge("env -v -v -v ls", home=HOME)
    assert verdict.decision == "deny"
    assert verdict.reason


def test_long_split_string_abbreviations_are_denied_within_the_time_limit() -> None:
    import time

    command = "env" + (" --s '-x " + "a" * 30_000 + "'") * 8 + " codex exec"
    start = time.monotonic()
    verdict = judge(command, home=HOME)
    # Well under the 10 s hook timeout, with room for a loaded machine.
    assert time.monotonic() - start < 8.0
    assert verdict.decision == "deny"
    assert verdict.reason


def test_a_command_over_the_length_limit_is_denied_before_it_is_split() -> None:
    import time

    start = time.monotonic()
    verdict = judge("ls " + "a" * (guard._MAX_COMMAND_CHARS + 1), home=HOME)
    assert time.monotonic() - start < 1.0
    assert verdict.decision == "deny"
    assert verdict.reason


def test_a_long_command_under_the_length_limit_is_judged() -> None:
    assert judge("ls " + "a" * 60_000, home=HOME) == Verdict("allow")


PYTHON_LINE = "print(f\"it's {x['a']} $(codex exec) `codex`\")  # don't\n"


@pytest.mark.parametrize("opener", ["<<'EOF'", '<<"EOF"', "<<-'EOF'"])
def test_a_long_quoted_python_heredoc_is_allowed(opener: str) -> None:
    body = PYTHON_LINE * 3000
    command = f"python3 - {opener}\n{body}EOF\necho done"
    assert 100_000 < len(command) < guard._MAX_COMMAND_CHARS
    assert judge(command, home=HOME) == Verdict("allow")
    assert judge(f"{command}; codex exec", home=HOME).decision == "deny"


def test_a_python_heredoc_over_the_length_limit_is_denied() -> None:
    body = PYTHON_LINE * (guard._MAX_COMMAND_CHARS // len(PYTHON_LINE) + 1)
    verdict = judge(f"python3 - <<'EOF'\n{body}EOF", home=HOME)
    assert verdict.decision == "deny"
    assert verdict.reason


# sudo shell mode: -s, -i and their long forms re-judge the joined command
# (m-guard-sudo-shell, #657). sudo may escape the words before it hands them to
# the shell; guard does not rely on that and judges both readings.

SUDO_SHELL_DENY = [
    "sudo -s 'ls; codex'",
    "sudo -i 'ls; codex exec'",
    "sudo -s 'true && claude -p hi'",
    "sudo -s 'echo x | /usr/local/bin/codex exec'",
    "sudo -s 'git push --force origin x'",
    "sudo -s 'gh pr merge 3'",
    "sudo -s 'cat ~/.rota/secrets/x'",
    r"sudo -s ls\; codex",
    "sudo -s -- 'ls; codex'",
    "sudo -E -s 'ls; codex'",
    "sudo -Es 'ls; codex'",
    "sudo -sE 'ls; codex'",
    "sudo -is 'ls; codex'",
    "sudo -u bob -s 'ls; codex'",
    "sudo -s -u bob 'ls; codex'",
    "sudo -iu bob 'ls; codex'",
    "sudo --shell 'ls; codex'",
    "sudo --login 'ls; codex'",
    "sudo --sh 'ls; codex'",
    "sudo --she 'ls; codex'",
    "sudo --log 'ls; codex'",
    "sudo --logi 'ls; codex'",
    "sudo -Z x -s 'ls; codex'",
    "sudo --zz x -s 'ls; codex'",
    "env sudo -s 'ls; codex'",
    "sudo env sudo -s 'ls; codex'",
    "nohup sudo -i 'ls; codex'",
    "bash -c \"sudo -s 'ls; codex'\"",
    "sudo -s \"bash -c 'codex'\"",
    "sudo -s 'sudo -s \"ls; codex\"'",
]


@pytest.mark.parametrize("command", SUDO_SHELL_DENY)
def test_sudo_shell_mode_rejudges_the_joined_command(command: str) -> None:
    verdict = judge(command, home=HOME)
    assert verdict.decision == "deny", command
    assert verdict.reason


def test_a_plain_word_judgment_does_not_hide_the_shell_mode_judgment() -> None:
    # The same wrapped words are judged without and with shell mode; a verdict
    # kept for one must not stand in for the other.
    verdict = judge("sudo 'ls; codex'; sudo -s 'ls; codex'", home=HOME)
    assert verdict.decision == "deny"
    verdict = judge("sudo -u bob 'ls; codex'; sudo -s 'ls; codex'", home=HOME)
    assert verdict.decision == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "sudo -s 'ls; rota resume x'",
        "sudo -i 'rota kill x'",
        "sudo -s 'true && rota selfcheck --apply claude'",
    ],
)
def test_sudo_shell_mode_keeps_an_ask(command: str) -> None:
    assert judge(command, home=HOME).decision == "ask"


@pytest.mark.parametrize(
    "command",
    [
        "sudo -s",
        "sudo -i",
        "sudo -s ls -la",
        "sudo -i -u bob ls",
        "sudo -s 'ls; pwd'",
        "sudo --login 'make install && echo done'",
        "sudo -E -s 'cd /tmp && ls'",
        "sudo -u bob ls codex",
    ],
)
def test_harmless_sudo_shell_commands_are_allowed(command: str) -> None:
    assert judge(command, home=HOME) == Verdict("allow")


_SUDO_SHELL_WORDS = [
    ["-s"],
    ["-i"],
    ["-Es"],
    ["-sE"],
    ["-is"],
    ["-iu", "root"],
    ["-nis"],
    ["--shell"],
    ["--login"],
    ["--sh"],
    ["--logi"],
]
_SHELL_DENIED_TAILS = [
    "ls; codex exec",
    "true && claude -p hi",
    "echo x | /usr/local/bin/codex exec",
    "(cd /tmp; codex)",
    "ls\ncodex exec",
    "x=$(codex exec)",
    "git push -f origin x",
]


def _generated_sudo_shell_commands(count: int) -> list[str]:
    import random
    import shlex

    rng = random.Random(657)
    commands = []
    for _ in range(count):
        options = [rng.choice(_WRAPPER_OPTION_WORDS["sudo"]) for _ in range(3)]
        options = options[: rng.randint(0, 3)]
        options.insert(rng.randint(0, len(options)), rng.choice(_SUDO_SHELL_WORDS))
        words = [word for option in options for word in option]
        if rng.random() < 0.3:
            words.append("--")
        tail = rng.choice(_SHELL_DENIED_TAILS)
        prefix = rng.choice(["", "env ", "nohup ", "sudo -u bob ", "env -i FOO=1 "])
        commands.append(f"{prefix}sudo {' '.join(words)} {shlex.quote(tail)}")
    return commands


@pytest.mark.parametrize("command", _generated_sudo_shell_commands(300))
def test_generated_sudo_shell_mode_never_allows_a_denied_command(
    command: str,
) -> None:
    # Invariant: a command guard denies stays denied when sudo runs it through
    # a shell, under any option order or reading of unknown options.
    verdict = judge(command, home=HOME)
    assert verdict.decision == "deny", command


def test_nested_sudo_shell_modes_are_judged_within_the_limits() -> None:
    import time

    started = time.monotonic()
    assert judge("sudo -s " * 3000 + "codex", home=HOME).decision == "deny"
    # Past the work limits the judgment fails closed, even for a harmless tail.
    assert judge("sudo -s " * 3000 + "ls", home=HOME).decision == "deny"
    nested = "sudo -s '" + "sudo -s " * 500 + "ls'"
    assert judge(nested, home=HOME).decision == "deny"
    assert time.monotonic() - started < 10


@pytest.mark.parametrize(
    "command",
    [
        "sudo -s 'rota kill x; codex'",
        r"sudo -s rota kill x\; codex",
        "sudo -i 'rota resume x && claude -p hi'",
        "sudo -s 'codex; rota selfcheck --apply claude'",
    ],
)
def test_deny_wins_over_ask_in_sudo_shell_mode(command: str) -> None:
    assert judge(command, home=HOME).decision == "deny", command


# Codex main: ask becomes deny (technical design 5.6, m-guard-codex)

ASK_COMMANDS = [
    "rota resume a",
    "rota kill a",
    "env rota kill 3",
    "rota selfcheck --apply codex",
    "rota selfcheck --rollback=claude",
]


@pytest.mark.parametrize("command", ASK_COMMANDS)
def test_codex_turns_ask_into_deny_with_the_prefix(command: str) -> None:
    asked = output(handle(payload(command), {"HOME": HOME}))
    assert asked["permissionDecision"] == "ask"
    inner = output(handle(payload(command), {"HOME": HOME}, agent="codex"))
    assert inner["permissionDecision"] == "deny"
    assert guard.APPROVAL_PREFIX == "사용자 승인 필요: "
    assert inner["permissionDecisionReason"] == (
        guard.APPROVAL_PREFIX + str(asked["permissionDecisionReason"])
    )


@pytest.mark.parametrize("command", ASK_COMMANDS + DENY + ALLOW)
def test_claude_agent_output_is_unchanged(command: str) -> None:
    environ = {"HOME": HOME}
    assert handle(payload(command), environ, agent="claude") == handle(
        payload(command), environ
    )


@pytest.mark.parametrize("command", DENY)
def test_codex_keeps_every_deny_unchanged(command: str) -> None:
    environ = {"HOME": HOME}
    assert handle(payload(command), environ, agent="codex") == handle(
        payload(command), environ
    )


@pytest.mark.parametrize("command", ALLOW)
def test_codex_passes_allowed_commands_without_output(command: str) -> None:
    assert handle(payload(command), {"HOME": HOME}, agent="codex") == ""


@pytest.mark.parametrize("command", ASK_COMMANDS + DENY + ALLOW)
def test_codex_never_asks(command: str) -> None:
    text = handle(payload(command), {"HOME": HOME}, agent="codex")
    assert '"ask"' not in text
    assert '"allow"' not in text


@pytest.mark.parametrize("agent", ["Codex", "CLAUDE", "", "gpt", "codex "])
@pytest.mark.parametrize("command", ["ls", "rota kill a"])
def test_an_unknown_agent_fails_closed(agent: str, command: str) -> None:
    assert handle(payload(command), {"HOME": HOME}, agent=agent) == (
        guard._FAILURE_OUTPUT
    )


@pytest.mark.parametrize(
    "text", ["", "not json", "[]", json.dumps({"tool_name": "Bash"})]
)
def test_codex_fails_closed_on_bad_input(text: str) -> None:
    assert handle(text, {"HOME": HOME}, agent="codex") == guard._FAILURE_OUTPUT


def test_codex_ignores_other_tools() -> None:
    assert (
        handle(payload("codex", tool="apply_patch"), {"HOME": HOME}, agent="codex")
        == ""
    )


# apply_patch paths (m-guard-codex)

# Measured on codex-cli 0.172.0 (2026-12-06).
SAMPLE_PATCH = (
    "*** Begin Patch\n*** Add File: notes/new.txt\n+x\n*** Update File: data.txt\n"
    "@@\n-fixture line\n+fixture line 2\n*** End Patch"
)


def patch(*headers: str) -> str:
    return "\n".join(["*** Begin Patch", *headers, "*** End Patch"])


def test_patch_paths_reads_the_measured_sample() -> None:
    assert guard.patch_paths(SAMPLE_PATCH) == ("notes/new.txt", "data.txt")


def test_patch_paths_reads_delete_and_move() -> None:
    text = patch(
        "*** Delete File: old.txt",
        "*** Update File: a.py",
        "*** Move to: b.py",
        "@@",
        "-x",
        "+y",
        "*** End of File",
    )
    assert guard.patch_paths(text) == ("old.txt", "a.py", "b.py")


def test_patch_paths_allows_one_trailing_newline() -> None:
    assert guard.patch_paths(SAMPLE_PATCH + "\n") == ("notes/new.txt", "data.txt")


def test_content_lines_are_not_paths() -> None:
    text = patch(
        "*** Add File: a.txt",
        "+*** Add File: ~/.rota/secrets/k",
        "+~/.rota/secrets/k",
        "*** Update File: b.txt",
        "@@ *** Delete File: c",
        "-*** Move to: e",
    )
    assert guard.patch_paths(text) == ("a.txt", "b.txt")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "*** End Patch",
        "*** Begin Patch",
        "*** Begin Patch\n*** End Patch",
        "x\n" + SAMPLE_PATCH,
        SAMPLE_PATCH + "\nx",
        SAMPLE_PATCH + "\n\n",
        patch("*** Add File: "),
        patch("*** Update File:"),
        patch("*** Rename File: a"),
        patch("*** Add File: a", "*** Copy File: b"),
        patch("*** Move to: b"),
        patch("*** Add File: a", "*** Move to: b"),
        patch("*** Delete File: a", "*** Move to: b"),
        patch("*** Begin Patch", "*** Add File: a"),
    ],
)
def test_patch_paths_rejects_a_bad_patch(text: str) -> None:
    with pytest.raises(ValueError):
        guard.patch_paths(text)


# handle_patch

CWD = HOME + "/work/repo"
SECRET_DENY = "비밀 파일 경로를 고치는 패치는 차단합니다."


def patch_payload(
    command: object, *, tool: object = "apply_patch", cwd: object = CWD
) -> str:
    return json.dumps(
        {"tool_name": tool, "cwd": cwd, "tool_input": {"command": command}}
    )


def test_handle_patch_allows_the_measured_sample() -> None:
    assert guard.handle_patch(patch_payload(SAMPLE_PATCH), {"HOME": HOME}) == ""


@pytest.mark.parametrize("tool", ["Bash", "Edit", "apply_patch ", "ApplyPatch"])
def test_handle_patch_passes_other_tools(tool: str) -> None:
    bad = patch("*** Add File: ~/.rota/secrets/k")
    assert guard.handle_patch(patch_payload(bad, tool=tool), {"HOME": HOME}) == ""


SECRET_SPELLINGS = [
    # (cwd, path)
    (CWD, "~/.rota/secrets"),
    (CWD, "~/.rota/secrets/key"),
    (CWD, "$HOME/.rota/secrets/key"),
    (CWD, "${HOME}/.rota/secrets/key"),
    (CWD, HOME + "/.rota/secrets/key"),
    (CWD, HOME + "//.rota//secrets/key"),
    (CWD, HOME + "/.rota/./secrets/a/../key"),
    (CWD, HOME + "/work/../.rota/secrets"),
    (CWD, "../../.rota/secrets/key"),
    (CWD, "./../../.rota/secrets/key"),
    (HOME, ".rota/secrets/key"),
    (HOME, "./.rota/secrets"),
    (HOME + "/.rota", "secrets/key"),
    (HOME + "/.rota/secrets", "key"),
    (HOME + "/.rota/secrets", "."),
    (HOME + "/.rota/secrets/sub", "../key"),
]


def secret_patches(path: str) -> list[str]:
    """Every header position a secret path can take, alone and after a safe one."""
    return [
        patch(f"*** Add File: {path}", "+x"),
        patch(f"*** Update File: {path}", "@@", "-a", "+b"),
        patch(f"*** Delete File: {path}"),
        patch("*** Update File: safe.txt", f"*** Move to: {path}", "@@", "-a", "+b"),
        patch("*** Add File: notes/ok.txt", "+x", f"*** Delete File: {path}"),
        patch(f"*** Update File: {path}", "*** Move to: safe.txt", "@@", "-a", "+b"),
    ]


@pytest.mark.parametrize(("cwd", "path"), SECRET_SPELLINGS)
def test_a_patch_under_secrets_is_always_denied(cwd: str, path: str) -> None:
    for text in secret_patches(path):
        inner = output(guard.handle_patch(patch_payload(text, cwd=cwd), {"HOME": HOME}))
        assert inner["permissionDecision"] == "deny", text
        assert inner["permissionDecisionReason"] == SECRET_DENY


def test_a_trailing_slash_on_home_is_the_same_home() -> None:
    text = patch("*** Add File: ~/.rota/secrets/k", "+x")
    inner = output(guard.handle_patch(patch_payload(text), {"HOME": HOME + "/"}))
    assert inner["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    ("cwd", "path"),
    [
        (CWD, "~/.rota/secrets-other/k"),
        (CWD, "~/.rota/secretsx"),
        (CWD, "~/.rota/secret/k"),
        (CWD, "notes/secrets/k"),
        (CWD, ".rota/secrets/k"),
        (CWD, "~/.rota/rota/tasks/x.md"),
        (HOME, ".rota/secrets-old/k"),
        (HOME + "/.rota/secrets", "../config"),
        ("/elsewhere", ".rota/secrets/k"),
    ],
)
def test_a_patch_near_secrets_is_allowed(cwd: str, path: str) -> None:
    for text in (
        patch(f"*** Add File: {path}", "+x"),
        patch(
            f"*** Update File: {HOME}/work/a.txt",
            f"*** Move to: {path}",
            "@@",
            "-a",
            "+b",
        ),
    ):
        assert guard.handle_patch(patch_payload(text, cwd=cwd), {"HOME": HOME}) == ""


def test_a_symlink_into_secrets_is_denied(tmp_path: Path) -> None:
    home = tmp_path / "home"
    secrets = home / ".rota" / "secrets"
    secrets.mkdir(parents=True)
    work = home / "work"
    work.mkdir()
    (work / "s").symlink_to(secrets)
    text = patch("*** Add File: s/new.key", "+x")
    inner = output(
        guard.handle_patch(patch_payload(text, cwd=str(work)), {"HOME": str(home)})
    )
    assert inner["permissionDecision"] == "deny"
    assert inner["permissionDecisionReason"] == SECRET_DENY


def test_a_symlinked_secrets_directory_is_denied_through_its_target(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    real = tmp_path / "vault"
    real.mkdir()
    (home / ".rota").mkdir(parents=True)
    (home / ".rota" / "secrets").symlink_to(real)
    text = patch("*** Update File: " + str(real / "k"), "@@", "-a", "+b")
    inner = output(
        guard.handle_patch(patch_payload(text, cwd=str(tmp_path)), {"HOME": str(home)})
    )
    assert inner["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        '"apply_patch"',
        "{}",
        json.dumps({"tool_name": None, "cwd": CWD, "tool_input": {"command": "x"}}),
        json.dumps({"tool_name": "", "cwd": CWD, "tool_input": {"command": "x"}}),
        json.dumps({"tool_name": 5, "cwd": CWD, "tool_input": {"command": "x"}}),
        json.dumps({"tool_name": "apply_patch", "cwd": CWD}),
        json.dumps({"tool_name": "apply_patch", "cwd": CWD, "tool_input": "x"}),
        json.dumps({"tool_name": "apply_patch", "cwd": CWD, "tool_input": {}}),
        patch_payload(5),
        patch_payload(None),
        patch_payload(SAMPLE_PATCH, cwd=None),
        patch_payload(SAMPLE_PATCH, cwd=5),
        patch_payload(SAMPLE_PATCH, cwd=""),
        patch_payload(SAMPLE_PATCH, cwd="work/repo"),
        json.dumps(
            {"tool_name": "apply_patch", "tool_input": {"command": SAMPLE_PATCH}}
        ),
        patch_payload("not a patch"),
        patch_payload("*** Begin Patch\n*** End Patch"),
        patch_payload(patch("*** Add File: ")),
        patch_payload(patch("*** Rename File: a")),
    ],
)
def test_handle_patch_fails_closed_on_bad_input(text: str) -> None:
    assert guard.handle_patch(text, {"HOME": HOME}) == guard._PATCH_FAILURE_OUTPUT
    assert output(guard._PATCH_FAILURE_OUTPUT)["permissionDecision"] == "deny"


@pytest.mark.parametrize("environ", [{}, {"HOME": ""}, {"HOME": "relative/home"}])
def test_handle_patch_fails_closed_without_an_absolute_home(
    environ: dict[str, str],
) -> None:
    assert guard.handle_patch(patch_payload(SAMPLE_PATCH), environ) == (
        guard._PATCH_FAILURE_OUTPUT
    )


def test_handle_patch_fails_closed_on_internal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(command: str) -> tuple[str, ...]:
        raise RuntimeError("boom")

    monkeypatch.setattr(guard, "patch_paths", broken)
    assert guard.handle_patch(patch_payload(SAMPLE_PATCH), {"HOME": HOME}) == (
        guard._PATCH_FAILURE_OUTPUT
    )


def test_handle_patch_denies_on_one_line() -> None:
    text = guard.handle_patch(
        patch_payload(patch("*** Delete File: ~/.rota/secrets/k")), {"HOME": HOME}
    )
    assert "\n" not in text
    assert output(text)["permissionDecision"] == "deny"


# Whitespace and case (second review of m-guard-codex, m-guard-codex-3)


def test_whitespace_around_headers_is_still_a_header() -> None:
    text = "\n".join(
        [
            " *** Begin Patch\r",
            "  *** Add File: a",
            "+x",
            "\t*** Delete File: b",
            "*** Update File: c  ",
            "*** Move to:   d\t",
            "@@",
            " context *** not a header",
            "*** Add File: e\r",
            "+y\r",
            "*** End Patch  ",
        ]
    )
    assert guard.patch_paths(text) == ("a", "b", "c", "d", "e")


@pytest.mark.parametrize(
    "header",
    [
        " *** Add File: {p}",
        "\t*** Add File: {p}",
        "   *** Delete File: {p}",
        "*** Delete File: {p}   ",
        "*** Add File:    {p}",
        "*** Add File: {p}\r",
        "\t *** Update File: {p} \t",
    ],
)
def test_a_padded_secret_header_is_denied(header: str) -> None:
    secret = "~/.rota/secrets/k"
    text = patch("*** Add File: notes/ok.txt", "+x", header.format(p=secret), "+y")
    inner = output(guard.handle_patch(patch_payload(text), {"HOME": HOME}))
    assert inner["permissionDecision"] == "deny"
    assert inner["permissionDecisionReason"] == SECRET_DENY


def test_a_crlf_patch_under_secrets_is_denied() -> None:
    text = patch(
        "*** Add File: notes/ok.txt", "+x", "*** Delete File: ~/.rota/secrets/k"
    )
    text = text.replace("\n", "\r\n")
    inner = output(guard.handle_patch(patch_payload(text), {"HOME": HOME}))
    assert inner["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "path",
    [
        "~/.ROTA/SECRETS/k",
        "~/.rota/Secrets",
        "~/.Rota/secrets/sub/k",
        HOME + "/.rota/SECRETS/k",
        HOME.upper() + "/.rota/secrets/k",
    ],
)
def test_case_variants_of_secrets_are_denied(path: str) -> None:
    text = patch(f"*** Add File: {path}", "+x")
    inner = output(guard.handle_patch(patch_payload(text), {"HOME": HOME}))
    assert inner["permissionDecision"] == "deny"
    assert inner["permissionDecisionReason"] == SECRET_DENY
