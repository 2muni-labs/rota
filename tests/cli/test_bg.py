"""rota bg: background rota commands and their notices (5.6, m-notice-bg)."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rota import bg, cli, config, store

TARGET = "rota"


@pytest.mark.parametrize(
    "argv",
    [
        ["rota", "run", "m-x"],
        ["rota", "wait", "m-x", "--merged"],
        ["rota", "review", "m-x", "--by", "codex"],
        ["rota", "explore", "/x/q.md"],
    ],
)
def test_validate_accepts_the_four_commands(argv: list[str]) -> None:
    bg.validate(argv)
    assert bg.ALLOWED == ("run", "wait", "review", "explore")


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["rota"],
        ["rota", "gate", "m-x"],
        ["rota", "pr", "m-x"],
        ["rota", "--version"],
        ["codex", "run"],
        ["/usr/local/bin/rota", "run", "m-x"],
        ["sh", "-c", "rota run m-x"],
        ["rota", "Run", "m-x"],
    ],
)
def test_validate_refuses_everything_else(argv: list[str]) -> None:
    with pytest.raises(bg.BgNotAllowedError):
        bg.validate(argv)
    assert issubclass(bg.BgNotAllowedError, ValueError)


def test_bg_dir_is_under_the_target_root(tmp_path: Path) -> None:
    assert (
        bg.bg_dir(tmp_path, TARGET) == config.target_paths(tmp_path, TARGET).root / "bg"
    )


def test_allocate_numbers_from_one_and_creates_private_files(tmp_path: Path) -> None:
    directory = tmp_path / "rota" / "bg"
    first = bg.allocate(directory)
    second = bg.allocate(directory)
    assert first == (1, directory / "1.out")
    assert second == (2, directory / "2.out")
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for _, path in (first, second):
        assert path.read_bytes() == b""
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_allocate_continues_after_the_largest_number(tmp_path: Path) -> None:
    directory = tmp_path / "bg"
    directory.mkdir()
    (directory / "7.out").write_text("old")
    (directory / "notes.txt").write_text("x")
    assert bg.allocate(directory) == (8, directory / "8.out")
    assert (directory / "7.out").read_text() == "old"


def test_concurrent_allocations_never_share_a_number(tmp_path: Path) -> None:
    directory = tmp_path / "bg"
    results: list[tuple[int, Path]] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def take() -> None:
        barrier.wait()
        got = bg.allocate(directory)
        with lock:
            results.append(got)

    threads = [threading.Thread(target=take) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    numbers = sorted(number for number, _ in results)
    assert numbers == list(range(1, 9))


@pytest.mark.parametrize(
    ("argv", "subject"),
    [
        (["rota", "run", "m-x"], "m-x"),
        (["rota", "wait", "--pr", "823", "--merged"], "823"),
        (["rota", "wait", "m-y", "--merged"], "m-y"),
        (["rota", "explore", "--form", "task", "/r/q.md"], "task"),
        (["rota", "review", "--by"], "-"),
        (["rota", "run"], "-"),
    ],
)
def test_notice_text(argv: list[str], subject: str) -> None:
    path = Path("/r/bg/3.out")
    assert bg.notice_text(3, argv, path) == (
        f"[rota-notice] bg 3 {argv[1]} {subject} 종료, 출력: /r/bg/3.out"
    )


class FakePopen:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, args: list[str], **kwargs: object) -> object:
        self.calls.append((list(args), kwargs))
        return object()


def test_launch_starts_a_detached_worker(tmp_path: Path) -> None:
    popen = FakePopen()
    environ = {"ROTA_TARGET": TARGET, "HOME": str(tmp_path)}
    bg_id, out_path = bg.launch(
        ["rota", "run", "m-x"],
        target=TARGET,
        rota_home=tmp_path,
        environ=environ,
        popen=popen,
    )
    assert (bg_id, out_path) == (1, bg.bg_dir(tmp_path, TARGET) / "1.out")
    assert out_path.is_file()
    [(args, kwargs)] = popen.calls
    assert args[:2] == [sys.executable, "-c"]
    assert "worker_main" in args[2]
    assert args[3:] == [TARGET, "1", str(out_path), "run", "m-x"]
    assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["close_fds"] is True
    assert kwargs["env"] == environ
    assert "shell" not in kwargs or kwargs["shell"] is False


def test_a_refused_launch_creates_nothing(tmp_path: Path) -> None:
    popen = FakePopen()
    with pytest.raises(bg.BgNotAllowedError):
        bg.launch(
            ["rota", "gate", "m-x"],
            target=TARGET,
            rota_home=tmp_path,
            environ={},
            popen=popen,
        )
    assert popen.calls == []
    assert not bg.bg_dir(tmp_path, TARGET).exists()


NOW = datetime(2026, 12, 7, 1, 0, tzinfo=UTC)


def test_run_worker_writes_output_and_one_notice(tmp_path: Path) -> None:
    out_path = tmp_path / "rota" / "bg" / "4.out"
    out_path.parent.mkdir(parents=True)
    out_path.write_bytes(b"")
    seen: list[tuple[list[str], dict[str, object]]] = []

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen.append((list(args), kwargs))
        stream = kwargs["stdout"]
        assert hasattr(stream, "write")
        stream.write(b'{"ok": true}\n')  # type: ignore[union-attr]
        return subprocess.CompletedProcess(args, 3)

    environ = {"ROTA_TARGET": TARGET}
    code = bg.run_worker(
        TARGET,
        4,
        out_path,
        ["wait", "m-x", "--merged"],
        rota_home=tmp_path,
        environ=environ,
        run=run,
        now=lambda: NOW,
    )
    assert code == 3
    [(args, kwargs)] = seen
    assert args[:2] == [sys.executable, "-c"]
    assert "main" in args[2]
    assert args[3:] == ["wait", "m-x", "--merged"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.STDOUT
    assert kwargs["env"] == environ
    assert out_path.read_bytes() == b'{"ok": true}\n'
    conn = store.connect(config.state_db_path(tmp_path))
    try:
        [item] = store.pending_notices(conn, target=TARGET)
    finally:
        conn.close()
    assert item.text == f"[rota-notice] bg 4 wait m-x 종료, 출력: {out_path}"
    assert (item.bg_id, item.exit_code, item.out_path) == (4, 3, str(out_path))
    assert item.created_at == NOW.isoformat()


def test_a_worker_that_cannot_start_the_command_still_queues_a_notice(
    tmp_path: Path,
) -> None:
    out_path = tmp_path / "rota" / "bg" / "1.out"
    out_path.parent.mkdir(parents=True)
    out_path.write_bytes(b"")

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise OSError("cannot start")

    code = bg.run_worker(
        TARGET,
        1,
        out_path,
        ["run", "m-x"],
        rota_home=tmp_path,
        environ={},
        run=run,
        now=lambda: NOW,
    )
    assert code == 127
    conn = store.connect(config.state_db_path(tmp_path))
    try:
        [item] = store.pending_notices(conn, target=TARGET)
    finally:
        conn.close()
    assert item.exit_code == 127


def test_a_real_background_command_queues_its_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rota_home = tmp_path / "home" / ".rota"
    environ = {
        **os.environ,
        "ROTA_HOME": str(rota_home),
        "ROTA_TARGET": TARGET,
        "HOME": str(tmp_path / "home"),
    }
    for name in ("ROTA_HUB", "GH_TOKEN", "GITHUB_TOKEN"):
        environ.pop(name, None)
    # An argument error ends at once without network, config or a hub.
    bg_id, out_path = bg.launch(
        ["rota", "wait", "--no-such-option"],
        target=TARGET,
        rota_home=rota_home,
        environ=environ,
    )
    deadline = time.monotonic() + 30
    items: tuple[store.Notice, ...] = ()
    while time.monotonic() < deadline:
        if config.state_db_path(rota_home).exists():
            conn = store.connect(config.state_db_path(rota_home))
            try:
                items = store.pending_notices(conn, target=TARGET)
            finally:
                conn.close()
            if items:
                break
        time.sleep(0.1)
    assert [item.bg_id for item in items] == [bg_id]
    assert items[0].exit_code == 64
    output = json.loads(out_path.read_text(encoding="utf-8"))
    assert output["ok"] is False


# CLI


def run_cli(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, object]]:
    code = cli.main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


def test_cli_bg_starts_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ROTA_HOME", str(tmp_path))
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    calls: list[dict[str, object]] = []

    def launch(argv: list[str], **kwargs: object) -> tuple[int, Path]:
        calls.append({"argv": list(argv), **kwargs})
        return 5, tmp_path / "rota" / "bg" / "5.out"

    monkeypatch.setattr(bg, "launch", launch)
    code, data = run_cli(["bg", "--", "rota", "run", "m-x"], monkeypatch, capsys)
    assert code == 0
    assert data == {
        "ok": True,
        "bg_id": 5,
        "out_path": str(tmp_path / "rota" / "bg" / "5.out"),
    }
    [call] = calls
    assert call["argv"] == ["rota", "run", "m-x"]
    assert call["target"] == TARGET
    assert call["rota_home"] == tmp_path


def test_cli_bg_refuses_other_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ROTA_HOME", str(tmp_path))
    monkeypatch.setenv("ROTA_TARGET", TARGET)
    code, data = run_cli(["bg", "--", "rota", "gate", "m-x"], monkeypatch, capsys)
    assert code == 64
    assert data["ok"] is False
    assert data["error"] == "bg_not_allowed"
    assert data["message"] == "rota bg는 rota run, wait, review, explore만 실행합니다."
    assert not bg.bg_dir(tmp_path, TARGET).exists()


def test_cli_bg_needs_a_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ROTA_HOME", str(tmp_path))
    monkeypatch.delenv("ROTA_TARGET", raising=False)
    code, data = run_cli(["bg", "--", "rota", "run", "m-x"], monkeypatch, capsys)
    assert code == 64
    assert data["error"] == "no_target"


# deliver_idle (m-notice-idle)


class FakePane:
    """Stands in for TmuxTerminal.paste_main; can play the UserPromptSubmit hook."""

    def __init__(self, rota_home: Path, *, end_wait: bool = True) -> None:
        self.rota_home = rota_home
        self.end_wait = end_wait
        self.pastes: list[tuple[str, str]] = []
        self.error: Exception | None = None
        self.lock = threading.Lock()

    def paste_main(self, text: str, *, buffer: str, sleep: object) -> None:
        with self.lock:
            self.pastes.append((text, buffer))
        if self.error is not None:
            raise self.error
        if self.end_wait:
            with db(self.rota_home) as conn:
                store.record_wait(
                    conn,
                    kind="wait_end",
                    target=TARGET,
                    session_id="s-1",
                    note="user_prompt_submit",
                    at=NOW.isoformat(),
                )


class db:
    def __init__(self, rota_home: Path) -> None:
        self.conn = store.connect(config.state_db_path(rota_home))

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, *exc: object) -> None:
        self.conn.close()


class Clock:
    def __init__(self) -> None:
        self.at = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.at += seconds


def idle_session(rota_home: Path) -> None:
    with db(rota_home) as conn:
        store.record_main_event(
            conn,
            kind="session_start",
            target=TARGET,
            actor="hook",
            at=NOW.isoformat(),
            session_id="s-1",
        )
        store.record_wait(
            conn,
            kind="wait_start",
            target=TARGET,
            session_id="s-1",
            note="idle_stop",
            at=NOW.isoformat(),
        )


def queue(rota_home: Path, *texts: str) -> list[int]:
    with db(rota_home) as conn:
        return [
            store.insert_notice(
                conn, target=TARGET, text=text, created_at=NOW.isoformat()
            )
            for text in texts
        ]


def pending(rota_home: Path) -> list[int]:
    with db(rota_home) as conn:
        return [n.id for n in store.pending_notices(conn, target=TARGET)]


def deliver(rota_home: Path, pane: FakePane, clock: Clock) -> tuple[int, ...]:
    return bg.deliver_idle(
        TARGET,
        rota_home=rota_home,
        terminal=pane,  # type: ignore[arg-type]
        now=lambda: NOW,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def test_the_settle_constants_and_buffer_name() -> None:
    assert bg.SETTLE_TIMEOUT_SEC == 10.0
    assert bg.SETTLE_INTERVAL_SEC == 0.2
    assert bg.notice_buffer("rota") == "rota-notice-rota"


def test_deliver_idle_pastes_every_queued_notice_once(tmp_path: Path) -> None:
    idle_session(tmp_path)
    ids = queue(tmp_path, "[rota-notice] one", "[rota-notice] two")
    pane = FakePane(tmp_path)
    clock = Clock()
    assert deliver(tmp_path, pane, clock) == tuple(ids)
    assert pane.pastes == [("[rota-notice] one\n[rota-notice] two", "rota-notice-rota")]
    assert pending(tmp_path) == []
    assert clock.sleeps == []
    with db(tmp_path) as conn:
        delivered = conn.execute("SELECT delivered_at FROM notices").fetchall()
    assert delivered == [(NOW.isoformat(),), (NOW.isoformat(),)]


def test_deliver_idle_keeps_the_lock_until_the_wait_ends_or_times_out(
    tmp_path: Path,
) -> None:
    idle_session(tmp_path)
    ids = queue(tmp_path, "[rota-notice] one")
    pane = FakePane(tmp_path, end_wait=False)
    clock = Clock()
    assert deliver(tmp_path, pane, clock) == tuple(ids)
    assert set(clock.sleeps) == {0.2}
    assert 10.0 <= sum(clock.sleeps) < 10.0 + 0.2 + 1e-9


@pytest.mark.parametrize(
    "setup",
    ["no_session", "busy", "other_note"],
)
def test_deliver_idle_does_nothing_unless_idle(tmp_path: Path, setup: str) -> None:
    if setup != "no_session":
        idle_session(tmp_path)
    with db(tmp_path) as conn:
        if setup == "busy":
            store.record_wait(
                conn,
                kind="wait_end",
                target=TARGET,
                session_id="s-1",
                note="user_prompt_submit",
                at=NOW.isoformat(),
            )
        if setup == "other_note":
            store.record_wait(
                conn,
                kind="wait_start",
                target=TARGET,
                session_id="s-1",
                note="idle_prompt",
                at=NOW.isoformat(),
            )
    ids = queue(tmp_path, "[rota-notice] one")
    pane = FakePane(tmp_path)
    assert deliver(tmp_path, pane, Clock()) == ()
    assert pane.pastes == []
    assert pending(tmp_path) == ids


def test_deliver_idle_without_notices_pastes_nothing(tmp_path: Path) -> None:
    idle_session(tmp_path)
    pane = FakePane(tmp_path)
    assert deliver(tmp_path, pane, Clock()) == ()
    assert pane.pastes == []


def test_a_failed_paste_returns_the_notices_to_the_queue(tmp_path: Path) -> None:
    from rota.terminal import TerminalError

    idle_session(tmp_path)
    ids = queue(tmp_path, "[rota-notice] one", "[rota-notice] two")
    pane = FakePane(tmp_path)
    pane.error = TerminalError("pane dead")
    clock = Clock()
    assert deliver(tmp_path, pane, clock) == ()
    assert len(pane.pastes) == 1
    assert pending(tmp_path) == ids
    assert clock.sleeps == []


def test_deliver_idle_makes_a_private_lock_file(tmp_path: Path) -> None:
    idle_session(tmp_path)
    queue(tmp_path, "[rota-notice] one")
    deliver(tmp_path, FakePane(tmp_path), Clock())
    directory = bg.bg_dir(tmp_path, TARGET)
    lock = directory / "inject.lock"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


def test_concurrent_workers_paste_into_an_idle_pane_only_once(
    tmp_path: Path,
) -> None:
    idle_session(tmp_path)
    queue(tmp_path, "[rota-notice] one", "[rota-notice] two")
    pane = FakePane(tmp_path)
    results: list[tuple[int, ...]] = []
    barrier = threading.Barrier(4)

    def work() -> None:
        barrier.wait()
        results.append(deliver(tmp_path, pane, Clock()))

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(pane.pastes) == 1
    assert sorted(results, key=len)[-1] != ()
    assert sum(1 for result in results if result) == 1
    assert pending(tmp_path) == []


def test_a_second_worker_waits_for_the_first_paste_to_settle(tmp_path: Path) -> None:
    """While one worker holds the lock, a second one blocks and then sees no idle."""
    idle_session(tmp_path)
    queue(tmp_path, "[rota-notice] one")
    first_pasted = threading.Event()
    release = threading.Event()

    class SlowPane(FakePane):
        def paste_main(self, text: str, *, buffer: str, sleep: object) -> None:
            super().paste_main(text, buffer=buffer, sleep=sleep)
            first_pasted.set()
            release.wait(timeout=10)

    pane = SlowPane(tmp_path)
    first = threading.Thread(target=lambda: deliver(tmp_path, pane, Clock()))
    first.start()
    assert first_pasted.wait(timeout=10)
    queue(tmp_path, "[rota-notice] two")
    second_result: list[tuple[int, ...]] = []
    second = threading.Thread(
        target=lambda: second_result.append(deliver(tmp_path, pane, Clock()))
    )
    second.start()
    time.sleep(0.3)
    assert second.is_alive()
    release.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert second_result == [()]
    assert len(pane.pastes) == 1
    assert len(pending(tmp_path)) == 1


def test_run_worker_delivers_after_writing_the_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_path = tmp_path / "rota" / "bg" / "2.out"
    out_path.parent.mkdir(parents=True)
    out_path.write_bytes(b"")
    calls: list[tuple[str, Path, list[int]]] = []

    def fake_deliver(target: str, *, rota_home: Path) -> tuple[int, ...]:
        calls.append((target, rota_home, pending(rota_home)))
        return ()

    monkeypatch.setattr(bg, "deliver_idle", fake_deliver)
    code = bg.run_worker(
        TARGET,
        2,
        out_path,
        ["run", "m-x"],
        rota_home=tmp_path,
        environ={},
        run=lambda args, **kwargs: subprocess.CompletedProcess(args, 0),
        now=lambda: NOW,
    )
    assert code == 0
    [(target, home, ids)] = calls
    assert (target, home) == (TARGET, tmp_path)
    assert len(ids) == 1


def test_a_failing_delivery_keeps_the_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_path = tmp_path / "rota" / "bg" / "3.out"
    out_path.parent.mkdir(parents=True)
    out_path.write_bytes(b"")

    def broken(target: str, *, rota_home: Path) -> tuple[int, ...]:
        raise RuntimeError("tmux gone")

    monkeypatch.setattr(bg, "deliver_idle", broken)
    code = bg.run_worker(
        TARGET,
        3,
        out_path,
        ["run", "m-x"],
        rota_home=tmp_path,
        environ={},
        run=lambda args, **kwargs: subprocess.CompletedProcess(args, 5),
        now=lambda: NOW,
    )
    assert code == 5
    assert len(pending(tmp_path)) == 1


# Daily report request (m-daily-launchd)


@pytest.mark.parametrize(
    ("now", "date"),
    [
        (datetime(2026, 12, 6, 23, 57, tzinfo=UTC), "2026-12-07"),
        (datetime(2026, 12, 7, 14, 59, 59, tzinfo=UTC), "2026-12-07"),
        (datetime(2026, 12, 7, 15, 0, tzinfo=UTC), "2026-12-08"),
        (datetime(2026, 12, 31, 15, 0, tzinfo=UTC), "2027-01-01"),
    ],
)
def test_kst_date_is_the_korean_calendar_day(now: datetime, date: str) -> None:
    assert bg.kst_date(now) == date


def test_the_daily_notice_text_matches_the_design() -> None:
    assert bg.daily_notice_text("2026-12-08") == (
        "[rota-notice] daily 2026-12-08: "
        "docs/daily/plan-report.md대로 일일 보고와 계획 초안을 쓰세요"
    )


DAILY_NOW = datetime(2026, 12, 7, 23, 57, tzinfo=UTC)


@pytest.fixture
def delivered(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake(target: str, *, rota_home: Path) -> tuple[int, ...]:
        calls.append(target)
        return ()

    monkeypatch.setattr(bg, "deliver_idle", fake)
    return calls


def daily_rows(rota_home: Path) -> list[tuple[str, str]]:
    with db(rota_home) as conn:
        return conn.execute(
            "SELECT target, text FROM notices ORDER BY target, id"
        ).fetchall()


def test_queue_daily_writes_one_notice_per_target(
    tmp_path: Path, delivered: list[str]
) -> None:
    result = bg.queue_daily(
        tmp_path, targets=["zeta", "alpha"], main_agent="codex", now=DAILY_NOW
    )
    assert result == (("alpha", "zeta"), ())
    text = bg.daily_notice_text("2026-12-08")
    assert daily_rows(tmp_path) == [("alpha", text), ("zeta", text)]
    assert delivered == ["alpha", "zeta"]


def test_queue_daily_twice_on_the_same_day_writes_nothing_new(
    tmp_path: Path, delivered: list[str]
) -> None:
    bg.queue_daily(tmp_path, targets=["alpha"], main_agent="codex", now=DAILY_NOW)
    with db(tmp_path) as conn:
        store.claim_notices(conn, target="alpha", at=DAILY_NOW.isoformat())
    later = DAILY_NOW.replace(hour=23, minute=59)
    result = bg.queue_daily(
        tmp_path, targets=["alpha", "beta"], main_agent="codex", now=later
    )
    assert result == (("beta",), ("alpha",))
    assert len(daily_rows(tmp_path)) == 2
    assert delivered == ["alpha", "beta"]


def test_queue_daily_writes_again_on_the_next_day(
    tmp_path: Path, delivered: list[str]
) -> None:
    bg.queue_daily(tmp_path, targets=["alpha"], main_agent="codex", now=DAILY_NOW)
    bg.queue_daily(
        tmp_path,
        targets=["alpha"],
        main_agent="codex",
        now=DAILY_NOW.replace(day=8),
    )
    assert [text for _, text in daily_rows(tmp_path)] == [
        bg.daily_notice_text("2026-12-08"),
        bg.daily_notice_text("2026-12-09"),
    ]


def test_queue_daily_for_a_claude_main_writes_nothing(
    tmp_path: Path, delivered: list[str]
) -> None:
    result = bg.queue_daily(
        tmp_path, targets=["alpha"], main_agent="claude", now=DAILY_NOW
    )
    assert result == ((), ())
    assert delivered == []
    assert not config.state_db_path(tmp_path).exists() or daily_rows(tmp_path) == []


def test_a_failing_delivery_does_not_stop_queue_daily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def broken(target: str, *, rota_home: Path) -> tuple[int, ...]:
        calls.append(target)
        raise RuntimeError("tmux gone")

    monkeypatch.setattr(bg, "deliver_idle", broken)
    result = bg.queue_daily(
        tmp_path, targets=["alpha", "beta"], main_agent="codex", now=DAILY_NOW
    )
    assert result == (("alpha", "beta"), ())
    assert calls == ["alpha", "beta"]
    assert len(daily_rows(tmp_path)) == 2
