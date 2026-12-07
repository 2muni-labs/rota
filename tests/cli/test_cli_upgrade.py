"""rota upgrade on the command line: arguments, environment, output and exit codes."""
# ruff: noqa: F811 - fixtures imported from test_cli are used as parameters

import importlib.metadata
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from rota import credentials, github, notify, upgrade
from rota.upgrade import UpgradeEnv, UpgradeOutcome, UpgradeReport
from test_cli import USAGE, Call, Env, assert_error, env, rota  # noqa: F401

STARTED = "2026-11-30T03:00:05+00:00"
TOKEN = "gh" + "s_" + "upgr4de" * 6


@dataclass
class Captured:
    calls: list[dict] = field(default_factory=list)
    report: UpgradeReport = field(
        default_factory=lambda: UpgradeReport(
            outcome=UpgradeOutcome.NONE, previous="0.26.5", started_at=STARTED
        )
    )
    during: object = None


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Captured:
    result = Captured()

    def fake(conn, upgrade_env: UpgradeEnv, **kwargs: object) -> UpgradeReport:
        result.calls.append({"env": upgrade_env, **kwargs})
        if callable(result.during):
            result.during(upgrade_env)
        return result.report

    monkeypatch.setattr(upgrade, "run_upgrade", fake)
    return result


def write_targets(env: Env, *, hub_path: Path | None = None) -> None:
    hub = env.hub if hub_path is None else hub_path
    (env.hub / "targets.toml").write_text(
        f"""
[targets.other]
path = "/srv/other"
github = "owner/other"
default_branch = "main"
setup_command = "true"
test_command = "true"
lint_command = "true"

[targets.rota]
path = "{hub}"
github = "owner/hubrepo"
default_branch = "main"
setup_command = "true"
test_command = "true"
lint_command = "true"
""",
        encoding="utf-8",
    )


def write_config(env: Env, text: str) -> None:
    env.rota_home.mkdir(parents=True, exist_ok=True)
    path = env.rota_home / "config"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *names: str) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir(exist_ok=True)
    for name in names:
        script = directory / name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}:/usr/bin:/bin")
    return directory


@pytest.mark.parametrize(
    ("args", "auto", "tag", "dry_run"),
    [
        (("upgrade",), False, None, False),
        (("upgrade", "--auto"), True, None, False),
        (("upgrade", "--auto", "--dry-run"), True, None, True),
        (("upgrade", "--tag", "v0.27.0"), False, "v0.27.0", False),
        (("upgrade", "--tag", "v0.27.0", "--dry-run"), False, "v0.27.0", True),
    ],
)
def test_arguments_reach_run_upgrade(
    rota: Call,
    env: Env,
    captured: Captured,
    args: tuple[str, ...],
    auto: bool,
    tag: str | None,
    dry_run: bool,
) -> None:
    write_targets(env)
    code, data = rota(*args)
    assert code == 0, data
    assert len(captured.calls) == 1
    call = captured.calls[0]
    assert (call["auto"], call["tag"], call["dry_run"], call["enabled"]) == (
        auto,
        tag,
        dry_run,
        True,
    )


def test_the_auto_switch_comes_from_the_config(
    rota: Call, env: Env, captured: Captured
) -> None:
    write_targets(env)
    write_config(env, "[upgrade]\nauto = false\n")
    captured.report = UpgradeReport(
        outcome=UpgradeOutcome.DISABLED, previous="0.26.5", started_at=STARTED
    )
    code, data = rota("upgrade", "--auto")
    assert code == 0
    assert captured.calls[0]["enabled"] is False
    assert data["outcome"] == "disabled"


@pytest.mark.parametrize(
    ("outcome", "code", "ok"),
    [
        (UpgradeOutcome.NONE, 0, True),
        (UpgradeOutcome.BUSY, 0, True),
        (UpgradeOutcome.READY, 0, True),
        (UpgradeOutcome.INSTALLED, 0, True),
        (UpgradeOutcome.REFUSED, 20, True),
        (UpgradeOutcome.ROLLED_BACK, 20, True),
        (UpgradeOutcome.FAILED, 70, False),
    ],
)
def test_the_output_is_the_report_and_the_exit_code_follows_the_outcome(
    rota: Call,
    env: Env,
    captured: Captured,
    outcome: UpgradeOutcome,
    code: int,
    ok: bool,
) -> None:
    write_targets(env)
    captured.report = UpgradeReport(
        outcome=outcome,
        previous="0.26.5",
        started_at=STARTED,
        reason="check_guard",
        tag="v0.27.0",
        backup="/x/state.pre-v0.27.0.20261130T030005Z.db",
        restored_db=True,
        hub_updated=True,
        resumed=("sample",),
        stale=("other",),
        stuck=("third",),
    )
    result = rota("upgrade", unchecked=code != 0)
    assert result == (
        code,
        {
            "ok": ok,
            "outcome": outcome.value,
            "previous": "0.26.5",
            "started_at": STARTED,
            "reason": "check_guard",
            "tag": "v0.27.0",
            "skipped_tag": None,
            "backup": "/x/state.pre-v0.27.0.20261130T030005Z.db",
            "restored_db": True,
            "hub_updated": True,
            "resumed": ["sample"],
            "stale": ["other"],
            "stuck": ["third"],
        },
    )


@pytest.mark.parametrize(
    "args",
    [
        ("upgrade", "--auto", "--tag", "v0.27.0"),
        ("upgrade", "--tag", "0.27.0"),
        ("upgrade", "--tag", "v0.27"),
        ("upgrade", "--tag", "v0.27.0-rc1"),
        ("upgrade", "--tag"),
        ("upgrade", "extra"),
    ],
)
def test_bad_arguments_are_a_usage_error(
    rota: Call, env: Env, captured: Captured, args: tuple[str, ...]
) -> None:
    write_targets(env)
    assert_error(rota(*args, unchecked=True), USAGE, "usage")
    assert captured.calls == []


def test_a_bad_config_is_a_config_error(
    rota: Call, env: Env, captured: Captured
) -> None:
    write_targets(env)
    write_config(env, "[upgrade]\nauto = 1\n")
    code, data = rota("upgrade", unchecked=True)
    assert code == USAGE
    assert data["ok"] is False
    assert captured.calls == []


def test_a_hub_without_its_target_is_refused(
    rota: Call, env: Env, captured: Captured, tmp_path: Path
) -> None:
    write_targets(env, hub_path=tmp_path / "elsewhere")
    code, data = rota("upgrade", unchecked=True)
    assert code == USAGE
    assert data["ok"] is False
    assert captured.calls == []


def test_the_environment_is_built_from_path_and_the_package(
    rota: Call,
    env: Env,
    captured: Captured,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_targets(env)
    directory = tools(tmp_path, monkeypatch, "uv", "rota", "tmux")
    assert rota("upgrade")[0] == 0
    built: UpgradeEnv = captured.calls[0]["env"]
    assert built.uv == directory / "uv"
    assert built.rota == directory / "rota"
    assert built.tmux == directory / "tmux"
    assert built.targets == ("other", "rota")
    assert built.uv.is_absolute() and built.rota.is_absolute()
    assert built.hub == env.hub
    assert built.rota_home == env.rota_home
    assert built.installed_version == importlib.metadata.version("rota")
    assert built.now().tzinfo is not None
    assert built.now().utcoffset().total_seconds() == 0


def test_missing_tools_are_none(
    rota: Call,
    env: Env,
    captured: Captured,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_targets(env)
    # Only the empty tools directory: a Linux runner has /usr/bin/tmux, so the
    # /usr/bin and /bin that tools() adds would find a real tmux there.
    monkeypatch.setenv("PATH", str(tools(tmp_path, monkeypatch)))
    assert rota("upgrade")[0] == 0
    built: UpgradeEnv = captured.calls[0]["env"]
    assert (built.uv, built.rota, built.tmux) == (None, None, None)
    assert built.targets == ("other", "rota")


def test_the_runner_runs_a_command_with_input_and_timeout(
    rota: Call, env: Env, captured: Captured
) -> None:
    write_targets(env)
    results: list = []
    captured.during = lambda built: results.append(
        built.run(["/bin/cat"], timeout=5, input="hello")
    )
    assert rota("upgrade")[0] == 0
    done = results[0]
    assert (done.returncode, done.stdout) == (0, "hello")


def test_the_release_lookup_uses_the_hub_target_and_an_app_token(
    rota: Call,
    env: Env,
    captured: Captured,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_targets(env)
    lookups: list[dict] = []
    answer = github.Release(
        tag="v0.27.0", draft=False, prerelease=False, author="github-actions[bot]"
    )

    def fake_release(**kwargs: str) -> github.Release:
        lookups.append(kwargs)
        return answer

    def fake_token(rota_home: Path, secrets: list[str]) -> str:
        assert rota_home == env.rota_home
        secrets.append(TOKEN)
        return TOKEN

    monkeypatch.setattr(github, "get_release", fake_release)
    monkeypatch.setattr(credentials, "issue_token", fake_token)
    results: list = []
    captured.during = lambda built: results.append(built.release("v0.27.0"))
    assert rota("upgrade")[0] == 0
    assert results == [answer]
    assert lookups == [{"github": "owner/hubrepo", "tag": "v0.27.0", "token": TOKEN}]


def test_a_token_failure_is_a_lookup_failure(
    rota: Call,
    env: Env,
    captured: Captured,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_targets(env)

    def broken(rota_home: Path, secrets: list[str]) -> str:
        raise RuntimeError("Token script failed or returned an empty token")

    monkeypatch.setattr(credentials, "issue_token", broken)
    raised: list = []

    def during(built: UpgradeEnv) -> None:
        with pytest.raises(github.GitHubError):
            built.release("v0.27.0")
        raised.append(True)

    captured.during = during
    assert rota("upgrade")[0] == 0
    assert raised == [True]


def test_notifications_carry_the_tag_as_the_level_and_the_target(
    rota: Call,
    env: Env,
    captured: Captured,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_targets(env)
    sent: list[tuple[str, dict]] = []

    def fake_send(event: str, **kwargs: object) -> notify.Outcome:
        sent.append((event, kwargs))
        return notify.Outcome.DISABLED

    monkeypatch.setattr(notify, "send", fake_send)

    def during(built: UpgradeEnv) -> None:
        built.notify("upgrade_done", "v0.27.0", "sample")
        built.notify("upgrade_failed", "v0.27.0", "")

    captured.during = during
    assert rota("upgrade")[0] == 0
    assert [event for event, _ in sent] == ["upgrade_done", "upgrade_failed"]
    assert [kwargs["target"] for _, kwargs in sent] == ["sample", ""]
    kwargs = sent[0][1]
    assert kwargs["level"] == "v0.27.0"
    assert kwargs["rota_home"] == env.rota_home
    assert kwargs["home"] == env.home


# --resume-only (ADR 0034)


@pytest.fixture
def resumed(monkeypatch: pytest.MonkeyPatch) -> Captured:
    result = Captured()

    def fake(conn, upgrade_env: UpgradeEnv, **kwargs: object) -> UpgradeReport:
        result.calls.append({"env": upgrade_env, **kwargs})
        return result.report

    monkeypatch.setattr(upgrade, "run_resume_only", fake)
    return result


def test_resume_only_runs_only_the_resume(
    rota: Call,
    env: Env,
    captured: Captured,
    resumed: Captured,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_targets(env)
    directory = tools(tmp_path, monkeypatch, "rota", "tmux")
    code, data = rota("upgrade", "--resume-only")
    assert code == 0, data
    assert captured.calls == []
    assert len(resumed.calls) == 1
    call = resumed.calls[0]
    assert set(call) == {"env", "enabled"}
    assert call["enabled"] is True
    built: UpgradeEnv = call["env"]
    assert built.uv is None
    assert built.rota == directory / "rota"
    assert built.tmux == directory / "tmux"
    assert built.targets == ("other", "rota")
    assert built.hub == env.hub
    assert built.rota_home == env.rota_home
    assert built.main_agent == "claude"


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_resume_only_passes_the_main_agent(
    rota: Call,
    env: Env,
    captured: Captured,
    resumed: Captured,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
) -> None:
    write_targets(env)
    write_config(env, f'[main]\nagent = "{agent}"\n')
    tools(tmp_path, monkeypatch, "rota", "tmux")
    code, data = rota("upgrade", "--resume-only")
    assert code == 0, data
    built: UpgradeEnv = resumed.calls[0]["env"]
    assert built.main_agent == agent


def test_resume_only_reads_the_auto_switch(
    rota: Call, env: Env, captured: Captured, resumed: Captured
) -> None:
    write_targets(env)
    write_config(env, "[upgrade]\nauto = false\n")
    resumed.report = UpgradeReport(
        outcome=UpgradeOutcome.DISABLED, previous="0.26.5", started_at=STARTED
    )
    code, data = rota("upgrade", "--resume-only")
    assert code == 0
    assert resumed.calls[0]["enabled"] is False
    assert data["outcome"] == "disabled"
    assert captured.calls == []


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (UpgradeOutcome.NONE, 0),
        (UpgradeOutcome.BUSY, 0),
        (UpgradeOutcome.DISABLED, 0),
    ],
)
def test_resume_only_outputs_its_report(
    rota: Call,
    env: Env,
    resumed: Captured,
    outcome: UpgradeOutcome,
    code: int,
) -> None:
    write_targets(env)
    resumed.report = UpgradeReport(
        outcome=outcome,
        previous="0.26.5",
        started_at=STARTED,
        reason="locked" if outcome is UpgradeOutcome.BUSY else None,
        resumed=("sample",),
        stale=("other",),
        stuck=("third",),
    )
    assert rota("upgrade", "--resume-only") == (
        code,
        {
            "ok": True,
            "outcome": outcome.value,
            "previous": "0.26.5",
            "started_at": STARTED,
            "reason": "locked" if outcome is UpgradeOutcome.BUSY else None,
            "tag": None,
            "skipped_tag": None,
            "backup": None,
            "restored_db": False,
            "hub_updated": False,
            "resumed": ["sample"],
            "stale": ["other"],
            "stuck": ["third"],
        },
    )


@pytest.mark.parametrize(
    "args",
    [
        ("upgrade", "--resume-only", "--auto"),
        ("upgrade", "--resume-only", "--tag", "v0.27.0"),
        ("upgrade", "--resume-only", "--dry-run"),
        ("upgrade", "--resume-only", "extra"),
    ],
)
def test_resume_only_refuses_other_switches(
    rota: Call,
    env: Env,
    captured: Captured,
    resumed: Captured,
    args: tuple[str, ...],
) -> None:
    write_targets(env)
    assert_error(rota(*args, unchecked=True), USAGE, "usage")
    assert captured.calls == []
    assert resumed.calls == []
