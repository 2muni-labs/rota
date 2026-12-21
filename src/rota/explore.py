"""rota explore: read-only Codex exploration with checked answers (design 4.16)."""

import fcntl
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from rota import proxy, review, runner
from rota.config import Config, ConfigError, Target, TargetPaths, validate_task_id
from rota.lanes import base, codex

EXPLORE_TIMEOUT_SEC = 900
QUESTION_LIMIT_BYTES = 8192


class ExploreError(Exception):
    """A refused explore: nothing ran, no slot or log was made."""


class ExploreOutcome(StrEnum):
    """How an explore run ended."""

    SAVED = "saved"
    INVALID = "invalid"
    FAILED = "failed"
    QUOTA = "quota"
    TIMEOUT = "timeout"
    BUSY = "busy"


class ExploreForm(StrEnum):
    """The answer form an explore run asks for (ADR 0040)."""

    ANSWER = "answer"
    TASK = "task"
    INVESTIGATE = "investigate"


@dataclass(frozen=True, slots=True, kw_only=True)
class ExploreRun:
    """The result of one explore run. It never holds answer text."""

    explore_id: str
    form: ExploreForm
    outcome: ExploreOutcome
    exit_code: int | None
    answer_path: Path
    log_path: Path | None
    claims: int
    unresolved: int
    proxy_denials: int


def explore_root(paths: TargetPaths) -> Path:
    """Return the target's runtime explore/ directory."""
    return paths.root / "explore"


def next_explore_log(logs: Path, explore_id: str) -> Path:
    """Return logs/explore/<n>.<k>.log for the next run, without creating it."""
    return runner.next_log_path(logs / "explore", explore_id)


def read_question(question: Path, paths: TargetPaths) -> tuple[str, str]:
    """Check a question file and return its id and text."""
    try:
        if not stat.S_ISREG(question.lstat().st_mode):
            raise ExploreError("Question must be a regular file, not a symlink")
        if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}\.md", question.name) is None:
            raise ExploreError("Question must be named <id>.md with a valid id")
        if question.resolve().parent != explore_root(paths).resolve():
            raise ExploreError("Question must be directly inside explore/")
        with question.open("rb") as stream:
            content = stream.read(QUESTION_LIMIT_BYTES + 1)
        if len(content) > QUESTION_LIMIT_BYTES:
            raise ExploreError("Question exceeds the byte limit")
        text = content.decode("utf-8")
        if not text.strip():
            raise ExploreError("Question must not be empty")
    except (OSError, UnicodeError, RuntimeError) as exc:
        raise ExploreError("Cannot read question as a regular UTF-8 file") from exc
    return question.stem, text


def resolve_dir(dir_arg: Path | None, *, target: Target, paths: TargetPaths) -> Path:
    """Return the real directory to explore: the target or one of its worktrees."""
    try:
        root = target.path.resolve()
        if dir_arg is None:
            return root
        directory = dir_arg.resolve()
        if directory == root or (
            directory.is_dir() and directory.parent == paths.worktrees.resolve()
        ):
            return directory
    except (OSError, RuntimeError) as exc:
        raise ExploreError("Cannot resolve explore directory") from exc
    raise ExploreError("Directory must be the target or one of its worktrees")


def explore_prompt(
    explore_id: str, question: str, form: ExploreForm = ExploreForm.ANSWER
) -> str:
    """Return the English prompt for an explore run."""
    purpose = "answer the question below"
    form_fields = ""
    if form is ExploreForm.TASK:
        purpose = "draft a task for the request below"
        form_fields = (
            '- "form": "task"\n'
            '- "draft": an object with exactly these fields:\n'
            '  - "purpose": the finished state in Korean, 1-600 characters.\n'
            '  - "grade": an object with exactly "value" ("L1", "L2", "L3", '
            'or "L3R") and "reason" (in Korean, 1-300 characters).\n'
            '  - "modify": 1-20 candidate paths or globs relative to the working '
            "directory, 1-300 characters each. Use forward slashes with no empty, "
            '".", or ".." parts. Do not include "tests" or paths under tests/.\n'
            '  - "read": 0-20 paths or globs to read, 1-300 characters each.\n'
            '  - "interfaces": 0-20 candidate signatures or schemas, '
            "1-300 characters each.\n"
            '  - "done": 1-10 completion criteria in Korean, 1-300 characters each.\n'
            '  - "verify": the verification command, 1-300 characters.\n'
            '  - "depends_on": 0-10 valid rota task ids, 1-64 characters each.\n'
        )
    elif form is ExploreForm.INVESTIGATE:
        purpose = "investigate the failure described below"
        form_fields = (
            '- "form": "investigate"\n'
            '- "investigation": an object with exactly these fields:\n'
            '  - "task_id": a valid rota task id, 1-64 characters.\n'
            '  - "failure": the observed failure in Korean, 1-600 characters.\n'
            '  - "reproduce": 1-10 steps or commands to reproduce the failure, '
            "1-300 characters each.\n"
            '  - "minimal_case": the smallest case that shows the failure, '
            "1-1200 characters.\n"
            '  - "causes": 1-10 candidate causes, each using the same fields and '
            'limits as a "claims" item. Cite existing files and lines.\n'
            '  - "decisions": 0-10 decisions for the main agent in Korean, '
            "1-300 characters each.\n"
        )
    return (
        f'Explore id: "{explore_id}"\n'
        f"Read the repository to {purpose}. "
        "Do not modify any files.\n"
        "Your final message must be exactly one JSON object with these fields:\n"
        f'- "explore_id": "{explore_id}"\n'
        f"{form_fields}"
        '- "claims": an array of at most 40 objects, each containing '
        '"statement" (one fact in Korean, 1-600 characters), '
        '"path" (a path relative to the working directory using forward slashes, '
        '1-300 characters), "line" (an integer line number starting at 1), and '
        '"method" ("read" or "grep"). Cite existing files and lines.\n'
        '- "unresolved": an array of at most 20 strings in Korean '
        "(1-300 characters each) describing what could not be confirmed.\n"
        "Use exactly these fields, with no Markdown fences or other text in "
        "the final message.\n\nQuestion:\n"
        f"{question}"
    )


def check_answer(
    text: str,
    *,
    explore_id: str,
    root: Path,
    form: ExploreForm = ExploreForm.ANSWER,
) -> dict[str, object]:
    """Return the parsed answer, or raise ValueError."""
    try:
        data = json.loads(text)
    except RecursionError as exc:
        raise ValueError("Answer JSON is nested too deeply") from exc
    fields = {"explore_id", "claims", "unresolved"}
    if form is ExploreForm.TASK:
        fields.update(("form", "draft"))
    elif form is ExploreForm.INVESTIGATE:
        fields.update(("form", "investigation"))
    if not isinstance(data, dict) or data.keys() != fields:
        raise ValueError("Invalid answer fields")
    if form is not ExploreForm.ANSWER and data["form"] != form.value:
        raise ValueError("Answer form must match the selected form")
    answer_id = data["explore_id"]
    if (
        not isinstance(answer_id, str)
        or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", answer_id) is None
        or answer_id != explore_id
    ):
        raise ValueError("Answer id must match the question")
    claims = data["claims"]
    unresolved = data["unresolved"]
    if not isinstance(claims, list) or len(claims) > 40:
        raise ValueError("Invalid claims array")
    if not isinstance(unresolved, list) or len(unresolved) > 20:
        raise ValueError("Invalid unresolved array")
    for item in unresolved:
        if not isinstance(item, str) or not 1 <= len(item) <= 300:
            raise ValueError("Invalid unresolved item")
    for claim in claims:
        _check_claim(claim, root)
    if form is ExploreForm.TASK:
        _check_draft(data["draft"])
    elif form is ExploreForm.INVESTIGATE:
        _check_investigation(data["investigation"], root)
    return data


def _check_claim(claim: object, root: Path) -> None:
    if not isinstance(claim, dict) or claim.keys() != {
        "statement",
        "path",
        "line",
        "method",
    }:
        raise ValueError("Invalid claim fields")
    statement = claim["statement"]
    path = claim["path"]
    line = claim["line"]
    if not isinstance(statement, str) or not 1 <= len(statement) <= 600:
        raise ValueError("Invalid claim statement")
    if not isinstance(path, str) or not 1 <= len(path) <= 300:
        raise ValueError("Invalid claim path")
    if type(line) is not int or line < 1:
        raise ValueError("Claim line must be a positive integer")
    if claim["method"] not in ("read", "grep"):
        raise ValueError("Invalid claim method")
    if path.startswith("/") or any(p in ("", ".", "..") for p in path.split("/")):
        raise ValueError("Claim path must be relative without dot or empty parts")
    try:
        file = (root / path).resolve()
        if not file.is_relative_to(root.resolve()) or not file.is_file():
            raise ValueError("Claim path must name a regular file inside the root")
        content = file.read_bytes()
    except (OSError, RuntimeError) as exc:
        raise ValueError("Cannot read claim file") from exc
    lines = content.count(b"\n") + int(bool(content) and not content.endswith(b"\n"))
    if line > lines:
        raise ValueError("Claim line is past the end of the file")


def _check_string(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise ValueError(f"Invalid {field} string")
    return value


def _check_list(value: object, field: str, minimum: int, maximum: int) -> list[object]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError(f"Invalid {field} array")
    return value


def _check_strings(value: object, field: str, minimum: int, maximum: int) -> None:
    for item in _check_list(value, field, minimum, maximum):
        _check_string(item, f"{field} item", 300)


def _check_task_id(value: object, field: str) -> None:
    task_id = _check_string(value, field, 64)
    try:
        validate_task_id(task_id)
    except ConfigError as exc:
        raise ValueError(f"Invalid task id in {field}") from exc


def _check_draft(draft: object) -> None:
    if not isinstance(draft, dict) or draft.keys() != {
        "purpose",
        "grade",
        "modify",
        "read",
        "interfaces",
        "done",
        "verify",
        "depends_on",
    }:
        raise ValueError("Invalid draft fields")
    _check_string(draft["purpose"], "purpose", 600)
    grade = draft["grade"]
    if not isinstance(grade, dict) or grade.keys() != {"value", "reason"}:
        raise ValueError("Invalid grade fields")
    if grade["value"] not in ("L1", "L2", "L3", "L3R"):
        raise ValueError("Invalid grade value")
    _check_string(grade["reason"], "grade reason", 300)
    for item in _check_list(draft["modify"], "modify", 1, 20):
        parts = _check_string(item, "modify item", 300).split("/")
        if parts[0] == "tests" or any(part in ("", ".", "..") for part in parts):
            raise ValueError(
                "Modify path must be relative with no dot or empty parts"
                " and must not start with a tests component"
            )
    _check_strings(draft["read"], "read", 0, 20)
    _check_strings(draft["interfaces"], "interfaces", 0, 20)
    _check_strings(draft["done"], "done", 1, 10)
    _check_string(draft["verify"], "verify", 300)
    for item in _check_list(draft["depends_on"], "depends_on", 0, 10):
        _check_task_id(item, "depends_on item")


def _check_investigation(investigation: object, root: Path) -> None:
    if not isinstance(investigation, dict) or investigation.keys() != {
        "task_id",
        "failure",
        "reproduce",
        "minimal_case",
        "causes",
        "decisions",
    }:
        raise ValueError("Invalid investigation fields")
    _check_task_id(investigation["task_id"], "task_id")
    _check_string(investigation["failure"], "failure", 600)
    _check_strings(investigation["reproduce"], "reproduce", 1, 10)
    _check_string(investigation["minimal_case"], "minimal_case", 1200)
    for cause in _check_list(investigation["causes"], "causes", 1, 10):
        _check_claim(cause, root)
    _check_strings(investigation["decisions"], "decisions", 0, 10)


def acquire_slot(paths: TargetPaths, explore_id: str, limit: int) -> int | None:
    """Hold <n>.lock and return its descriptor, or None when busy."""
    root = explore_root(paths)
    fd: int | None = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".slots.lock").open("a+b") as guard:
            fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
            active = 0
            same_question = False
            for lock in root.glob("*.lock"):
                if lock.name == ".slots.lock":
                    continue
                try:
                    handle = lock.open("r+b")
                except FileNotFoundError:
                    continue
                with handle:
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        active += 1
                        same_question |= lock.name == f"{explore_id}.lock"
                    else:
                        lock.unlink(missing_ok=True)
            if same_question or active >= limit:
                return None
            lock = root / f"{explore_id}.lock"
            try:
                fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
                return fd
            except BaseException:
                if fd is not None:
                    with suppress(OSError):
                        lock.unlink(missing_ok=True)
                    with suppress(OSError):
                        os.close(fd)
                raise
    except BaseException as exc:
        if isinstance(exc, OSError):
            raise ExploreError("Cannot acquire explore slot") from exc
        raise


def release_slot(paths: TargetPaths, explore_id: str, fd: int) -> None:
    """Remove <n>.lock, then close the descriptor that held it."""
    try:
        (explore_root(paths) / f"{explore_id}.lock").unlink(missing_ok=True)
    finally:
        os.close(fd)


def _save_answer(path: Path, answer: dict[str, object]) -> None:
    """Replace an answer atomically, removing a temporary file on failure."""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(answer, stream, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run_explore(
    question: Path,
    *,
    dir_arg: Path | None,
    target: Target,
    config: Config,
    paths: TargetPaths,
    environ: Mapping[str, str],
    model: str,
    timeout_sec: int | None = None,
    form: ExploreForm = ExploreForm.ANSWER,
) -> ExploreRun:
    """Run one explore question under the Codex review sandbox."""
    explore_id, question_text = read_question(question, paths)
    worktree = resolve_dir(dir_arg, target=target, paths=paths)
    fd = acquire_slot(paths, explore_id, config.limits.lane_a)
    answer_path = explore_root(paths) / f"{explore_id}.json"
    log_path: Path | None = None
    px: proxy.AllowlistProxy | None = None
    tmpdir: Path | None = None
    process: subprocess.Popen[bytes] | None = None

    def finish(
        outcome: ExploreOutcome,
        exit_code: int | None,
        *,
        claims: int = 0,
        unresolved: int = 0,
    ) -> ExploreRun:
        if px is not None:
            px.stop()
        return ExploreRun(
            explore_id=explore_id,
            form=form,
            outcome=outcome,
            exit_code=exit_code,
            answer_path=answer_path,
            log_path=log_path,
            claims=claims,
            unresolved=unresolved,
            proxy_denials=len(px.denials()) if px is not None else 0,
        )

    if fd is None:
        return finish(ExploreOutcome.BUSY, None)
    try:
        try:
            log_path = next_explore_log(paths.logs, explore_id)
            output_path = log_path.with_suffix(".out")
            proxy_log = log_path.with_suffix(".proxy.log")
            log_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.unlink(missing_ok=True)
            hub = Path(environ["ROTA_HUB"])
            if not hub.is_absolute():
                raise base.LaneError("Codex exploration requires an absolute ROTA_HUB")
            hosts = proxy.load_proxy_hosts(hub)
            tmpdir = Path(tempfile.mkdtemp(prefix="rota-codex-")).resolve()
            listener = codex.fake_proxy_listener(environ)
            if listener is None:
                px = proxy.AllowlistProxy(hosts, proxy_log)
            else:
                px = proxy.AllowlistProxy(hosts, proxy_log, listener_factory=listener)
            port = px.start()
            command = codex.build_review_command(
                worktree=worktree,
                prompt=explore_prompt(explore_id, question_text, form),
                output_path=output_path,
                model=model,
                effort=review.REVIEW_EFFORT,
                config=config,
                environ=environ,
                run_sandbox=codex.CodexSandbox(port=port, tmpdir=tmpdir),
            )
            with (
                tempfile.TemporaryFile(dir=log_path.parent) as stdin,
                log_path.open("xb") as log,
            ):
                stdin.write(command.stdin_text.encode("utf-8"))
                stdin.seek(0)
                process = subprocess.Popen(
                    list(command.argv),
                    cwd=command.cwd,
                    env=dict(command.env),
                    stdin=stdin,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        except Exception:
            if process is not None:
                runner.stop_process(process)
            return finish(ExploreOutcome.FAILED, None)

        timed_out = False
        proxy_stopped = False
        deadline = time.monotonic() + (
            EXPLORE_TIMEOUT_SEC if timeout_sec is None else timeout_sec
        )
        try:
            while True:
                if not px.alive():
                    runner.stop_process(process)
                    proxy_stopped = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    runner.stop_process(process)
                    timed_out = True
                    break
                try:
                    process.wait(timeout=min(runner.PROXY_POLL_SEC, remaining))
                except subprocess.TimeoutExpired:
                    continue
                proxy_stopped = not px.alive()
                runner._send(process.pid, set(), signal.SIGKILL)
                break
        finally:
            px.stop()

        exit_code = process.returncode
        if timed_out:
            return finish(ExploreOutcome.TIMEOUT, exit_code)
        if proxy_stopped:
            return finish(ExploreOutcome.FAILED, exit_code)
        if exit_code == 0 and output_path.is_file():
            try:
                if (
                    codex.command_events(
                        log_path.read_text(encoding="utf-8", errors="replace")
                    )
                    == 0
                ):
                    return finish(ExploreOutcome.INVALID, exit_code)
                answer = check_answer(
                    output_path.read_text(encoding="utf-8"),
                    explore_id=explore_id,
                    root=worktree,
                    form=form,
                )
            except OSError, ValueError:
                return finish(ExploreOutcome.INVALID, exit_code)
            try:
                _save_answer(answer_path, answer)
            except OSError, UnicodeError:
                return finish(ExploreOutcome.FAILED, exit_code)
            return finish(
                ExploreOutcome.SAVED,
                exit_code,
                claims=len(answer["claims"]),
                unresolved=len(answer["unresolved"]),
            )
        if codex.hit_usage_limit(
            log_path,
            patterns=base.patterns_for(config, codex.PROVIDER),
            environ=environ,
        ):
            return finish(ExploreOutcome.QUOTA, exit_code)
        return finish(ExploreOutcome.FAILED, exit_code)
    except BaseException:
        if process is not None:
            runner.stop_process(process)
        raise
    finally:
        try:
            if px is not None:
                px.stop()
        finally:
            try:
                if tmpdir is not None:
                    shutil.rmtree(tmpdir, ignore_errors=True)
            finally:
                release_slot(paths, explore_id, fd)
