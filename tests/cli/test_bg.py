"""rota bg: background rota commands and their notices (5.6, m-notice-bg)."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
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


# deliver: codex queue (ADR 0060 D9)


@contextmanager
def db(rota_home: Path) -> Iterator[sqlite3.Connection]:
    conn = store.connect(config.state_db_path(rota_home))
    try:
        yield conn
    finally:
        conn.close()


CODEX = "/opt/codex"
SESSION = "0198a5b2-1111-7000-8000-000000000001"


def codex_main(rota_home: Path, session: str | None = SESSION) -> None:
    """A Codex main whose session has started."""
    path = config.config_path(rota_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'[main]\nagent = "codex"\n[agents]\ncodex = "{CODEX}"\n', encoding="utf-8"
    )
    with db(rota_home) as conn:
        store.record_main_event(
            conn,
            kind="session_start",
            target=TARGET,
            actor="hook",
            at=NOW.isoformat(),
            session_id=session,
        )


def queue(rota_home: Path, *texts: str, target: str = TARGET) -> list[int]:
    with db(rota_home) as conn:
        return [
            store.insert_notice(
                conn, target=target, text=text, created_at=NOW.isoformat()
            )
            for text in texts
        ]


def pending(rota_home: Path) -> list[int]:
    with db(rota_home) as conn:
        return [item.id for item in store.pending_notices(conn, target=TARGET)]


class Queue:
    """Stands in for subprocess.run of codex queue."""

    def __init__(self, code: int = 0, error: Exception | None = None) -> None:
        self.code = code
        self.error = error
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(
        self, args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((list(args), kwargs))
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(args, self.code)


def deliver(rota_home: Path, run: Queue, **environ: str) -> tuple[int, ...]:
    return bg.deliver(
        TARGET, rota_home=rota_home, environ=environ, run=run, now=lambda: NOW
    )


def test_deliver_queues_every_notice_in_one_message(tmp_path: Path) -> None:
    codex_main(tmp_path)
    ids = queue(tmp_path, "[rota-notice] one", "[rota-notice] two")
    other = queue(tmp_path, "[rota-notice] other", target="other")
    run = Queue()
    result = deliver(
        tmp_path, run, PATH="/bin", GH_TOKEN="a", GITHUB_TOKEN="b", CODEX_HOME="/user"
    )
    assert result == tuple(ids)
    [(args, kwargs)] = run.calls
    assert args == [
        CODEX,
        "queue",
        "--thread",
        SESSION,
        "--message",
        "[rota-notice] one\n[rota-notice] two",
    ]
    assert kwargs["env"] == {"PATH": "/bin", "CODEX_HOME": str(tmp_path / "codex-main")}
    assert kwargs["timeout"] == bg.QUEUE_TIMEOUT_SEC
    for name in ("stdin", "stdout", "stderr"):
        assert kwargs[name] is subprocess.DEVNULL
    assert pending(tmp_path) == []
    with db(tmp_path) as conn:
        rows = conn.execute(
            "SELECT id FROM notices WHERE delivered_at = ? ORDER BY id",
            (NOW.isoformat(),),
        ).fetchall()
        assert [item.id for item in store.pending_notices(conn, target="other")] == (
            other
        )
    assert [row[0] for row in rows] == ids
    assert deliver(tmp_path, run) == ()
    assert len(run.calls) == 1


@pytest.mark.parametrize(
    "run",
    [
        Queue(1),
        Queue(-9),
        Queue(error=OSError("no codex")),
        Queue(error=subprocess.TimeoutExpired("codex", 60)),
    ],
    ids=["exit-1", "killed", "cannot-start", "timeout"],
)
def test_a_failed_queue_keeps_the_notices_for_the_next_delivery(
    tmp_path: Path, run: Queue
) -> None:
    codex_main(tmp_path)
    ids = queue(tmp_path, "[rota-notice] one")
    assert deliver(tmp_path, run) == ()
    assert len(run.calls) == 1
    assert pending(tmp_path) == ids
    ids += queue(tmp_path, "[rota-notice] two")
    again = Queue()
    assert deliver(tmp_path, again) == tuple(ids)
    assert again.calls[0][0][-1] == "[rota-notice] one\n[rota-notice] two"


def test_deliver_uses_the_last_session(tmp_path: Path) -> None:
    codex_main(tmp_path)
    codex_main(tmp_path, "0198a5b2-2222-7000-8000-000000000002")
    queue(tmp_path, "[rota-notice] one")
    run = Queue()
    deliver(tmp_path, run)
    assert run.calls[0][0][3] == "0198a5b2-2222-7000-8000-000000000002"


@pytest.mark.parametrize(
    "case", ["claude-main", "no-codex-path", "no-session", "no-session-id"]
)
def test_deliver_runs_nothing_without_a_codex_main_session(
    tmp_path: Path, case: str
) -> None:
    if case != "no-session":
        codex_main(tmp_path, None if case == "no-session-id" else SESSION)
    else:
        codex_main(tmp_path)
        with db(tmp_path) as conn:
            conn.execute("DELETE FROM events")
    if case == "claude-main":
        text = f'[agents]\ncodex = "{CODEX}"\n'
        config.config_path(tmp_path).write_text(text, encoding="utf-8")
    elif case == "no-codex-path":
        text = '[main]\nagent = "codex"\n'
        config.config_path(tmp_path).write_text(text, encoding="utf-8")
    ids = queue(tmp_path, "[rota-notice] one")
    run = Queue()
    assert deliver(tmp_path, run) == ()
    assert run.calls == []
    assert pending(tmp_path) == ids


def test_deliver_without_notices_runs_nothing(tmp_path: Path) -> None:
    codex_main(tmp_path)
    run = Queue()
    assert deliver(tmp_path, run) == ()
    assert run.calls == []


def test_deliver_makes_a_private_lock_file(tmp_path: Path) -> None:
    codex_main(tmp_path)
    queue(tmp_path, "[rota-notice] one")
    deliver(tmp_path, Queue())
    lock = bg.bg_dir(tmp_path, TARGET) / "deliver.lock"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


def test_concurrent_deliveries_send_each_notice_once(tmp_path: Path) -> None:
    codex_main(tmp_path)
    ids = queue(tmp_path, *(f"[rota-notice] {n}" for n in range(4)))
    sent: list[str] = []
    results: list[tuple[int, ...]] = []
    barrier = threading.Barrier(4)

    def slow(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        sent.append(args[-1])
        time.sleep(0.05)
        return subprocess.CompletedProcess(args, 0)

    def work() -> None:
        barrier.wait()
        results.append(
            bg.deliver(
                TARGET, rota_home=tmp_path, environ={}, run=slow, now=lambda: NOW
            )
        )

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(sent) == 1
    assert sorted(results) == [(), (), (), tuple(ids)]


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

    monkeypatch.setattr(bg, "deliver", fake_deliver)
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
        raise RuntimeError("codex gone")

    monkeypatch.setattr(bg, "deliver", broken)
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

    monkeypatch.setattr(bg, "deliver", fake)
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
        ids = [n.id for n in store.pending_notices(conn, target="alpha")]
        store.mark_delivered(conn, ids=ids, at=DAILY_NOW.isoformat())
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
        raise RuntimeError("codex gone")

    monkeypatch.setattr(bg, "deliver", broken)
    result = bg.queue_daily(
        tmp_path, targets=["alpha", "beta"], main_agent="codex", now=DAILY_NOW
    )
    assert result == (("alpha", "beta"), ())
    assert calls == ["alpha", "beta"]
    assert len(daily_rows(tmp_path)) == 2
