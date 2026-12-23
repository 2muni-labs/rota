"""runner.kill_group: the public group kill that review and explore use."""

import ast
import os
import signal
import subprocess
import sys
from pathlib import Path

from rota import runner

SRC = Path(runner.__file__).resolve().parent


def test_kill_group_kills_every_process_in_the_group() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        runner.kill_group(process.pid)
        assert process.wait(timeout=10) == -signal.SIGKILL
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def test_kill_group_ignores_a_gone_group() -> None:
    process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    process.wait(timeout=10)
    assert runner.kill_group(process.pid) is None


def private_send_uses(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "runner"
            and node.attr == "_send"
        ):
            found.append(f"{path.relative_to(SRC)}:{node.lineno} runner.{node.attr}")
        if isinstance(node, ast.ImportFrom) and node.module == "rota.runner":
            for alias in node.names:
                if alias.name == "_send":
                    found.append(f"{path.relative_to(SRC)}:{node.lineno} {alias.name}")
    return found


def test_no_module_but_runner_uses_send() -> None:
    uses: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if path.name != "runner.py" or path.parent != SRC:
            uses.extend(private_send_uses(path))
    assert uses == []


def test_review_and_explore_kill_through_kill_group() -> None:
    for name in ("review.py", "explore.py"):
        text = (SRC / name).read_text(encoding="utf-8")
        assert "runner.kill_group(process.pid)" in text, name
