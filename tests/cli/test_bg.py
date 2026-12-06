"""rota bg: background rota commands and their notices (5.6, m-notice-bg)."""

import json
import os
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
