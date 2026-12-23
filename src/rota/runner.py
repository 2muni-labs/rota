"""rota run: start a sub-agent, stop it on time, and classify how it ended."""

import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from rota import gate, lanes, proxy, results, store
from rota.config import Config, Target, TargetPaths
from rota.lanes import base, codex
from rota.models import FailureReason, Lane, Outcome, Run, TaskState
from rota.results import TaskResult
from rota.taskfile import TaskFileError, parse_task

TERM_GRACE_SEC = 10
KILL_SUMMARY = "rota kill로 중단했습니다."
PROXY_POLL_SEC = 0.5
LANE_ERROR_SUMMARY = "Codex 실행 명령을 만들지 못했습니다"
LANE_ERROR_DETAIL_LIMIT = 200


class RunError(Exception):
    """A task cannot start. Its state has not changed."""


def next_log_path(logs: Path, task_id: str) -> Path:
    """Return the path for a task's next numbered log, without creating it."""
    pattern = re.compile(rf"{re.escape(task_id)}\.(\d+)\.log")
    highest = 0
    try:
        with os.scandir(logs) as entries:
            for entry in entries:
                if (match := pattern.fullmatch(entry.name)) and entry.is_file():
                    highest = max(highest, int(match[1]))
    except FileNotFoundError:
        pass
    return logs / f"{task_id}.{highest + 1}.log"


def rejected_path(log_path: Path) -> Path:
    """<dir>/<id>.<n>.log -> <dir>/<id>.<n>.rejected-result.json."""
    return log_path.with_suffix(".rejected-result.json")


def latest_log_path(logs: Path, task_id: str) -> Path | None:
    """The highest numbered <id>.<n>.log of this task, or None."""
    pattern = re.compile(rf"{re.escape(task_id)}\.(\d+)\.log")
    latest: Path | None = None
    highest = -1
    try:
        with os.scandir(logs) as entries:
            for entry in entries:
                if (match := pattern.fullmatch(entry.name)) and entry.is_file():
                    number = int(match[1])
                    if number > highest:
                        highest = number
                        latest = logs / entry.name
    except FileNotFoundError:
        pass
    return latest


def append_note(result: TaskResult, note: str) -> TaskResult:
    """Return result with note appended to unresolved, cut to SUMMARY_LIMIT."""
    note = note[: results.SUMMARY_LIMIT]
    remaining = results.SUMMARY_LIMIT - len(note)
    unresolved: list[str] = []
    for item in result.unresolved:
        if remaining == 0:
            break
        kept = item[:remaining]
        unresolved.append(kept)
        remaining -= len(kept)
    return replace(
        result, summary=result.summary[:remaining], unresolved=(*unresolved, note)
    )


def log_label(log_path: Path, environ: Mapping[str, str]) -> str:
    """Return the log path as a sub-agent reports it, with the home as a tilde."""
    if home := environ.get("HOME"):
        try:
            return "~/" + str(log_path.relative_to(home))
        except ValueError:
            pass
    return str(log_path)


def _ps(*args: str) -> str:
    try:
        result = subprocess.run(
            ["ps", *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError:
        return ""
    return result.stdout if result.returncode == 0 else ""


def process_started_at(pid: int) -> str:
    """Return a process's start time from ps, or an empty string if ps cannot tell."""
    return _ps("-o", "lstart=", "-p", str(pid)).strip()


def process_table() -> dict[int, tuple[int, str]]:
    """Return each process's parent and start time, or an empty dict without ps."""
    table: dict[int, tuple[int, str]] = {}
    for line in _ps("-axo", "pid=,ppid=,lstart=").splitlines():
        columns = line.split(maxsplit=2)
        if len(columns) < 2:
            continue
        pid, ppid = map(int, columns[:2])
        started_at = columns[2].strip() if len(columns) == 3 else ""
        table[pid] = (ppid, started_at)
    return table


def descendants(root: int) -> set[int]:
    """Return a process's descendants from ps, or an empty set if ps cannot tell."""
    return _descendants(root, process_table())


def _descendants(root: int, table: dict[int, tuple[int, str]]) -> set[int]:
    children: dict[int, list[int]] = {}
    for pid, (ppid, _) in table.items():
        children.setdefault(ppid, []).append(pid)
    found = {root}
    pending = [root]
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in found:
                found.add(child)
                pending.append(child)
    return found - {root}


def _send(pgid: int, pids: set[int], sig: signal.Signals) -> None:
    """Signal the group and any descendants that started separate sessions."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError, PermissionError:
        pass
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError, PermissionError:
            pass


def kill_group(pgid: int) -> None:
    """SIGKILL a process group; a gone or foreign group is ignored."""
    _send(pgid, set(), signal.SIGKILL)


def _kill(pgid: int, pids: set[int], before: dict[int, tuple[int, str]]) -> None:
    """Kill the group and recorded descendants whose start times still match."""
    after = process_table()
    matching: set[int] = set()
    for pid in pids:
        started_at = before[pid][1]
        if started_at and pid in after and after[pid][1] == started_at:
            matching.add(pid)
    _send(pgid, matching, signal.SIGKILL)


def stop_process(process: subprocess.Popen[bytes]) -> None:
    """Stop a process, its group and its descendants: SIGTERM, then SIGKILL."""
    before = process_table()
    pids = _descendants(process.pid, before)
    _send(process.pid, pids, signal.SIGTERM)
    try:
        process.wait(timeout=TERM_GRACE_SEC)
    except subprocess.TimeoutExpired:
        pass
    _kill(process.pid, pids, before)
    process.wait()


def process_alive(pid: int, started_at: str) -> bool:
    """True only if started_at is non-empty and equals process_started_at(pid)."""
    return bool(started_at) and started_at == process_started_at(pid)


def stop_pid(
    pid: int,
    started_at: str,
    *,
    alive: Callable[[int, str], bool] = process_alive,
    grace_sec: float = TERM_GRACE_SEC,
    poll_sec: float = 0.1,
) -> bool:
    """Stop a recorded agent that this process did not start.

    If alive(pid, started_at) is false, send nothing and return False. Otherwise
    record the descendants, send SIGTERM to the group pid and those descendants,
    poll alive every poll_sec until grace_sec passes, and if it is still alive,
    send SIGKILL to the group and descendants with matching start times.
    Return True.
    """
    if not alive(pid, started_at):
        return False
    before = process_table()
    pids = _descendants(pid, before)
    _send(pid, pids, signal.SIGTERM)
    deadline = time.monotonic() + grace_sec
    while alive(pid, started_at):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _kill(pid, pids, before)
            break
        time.sleep(min(poll_sec, remaining))
    return True


def _reject_report(source: Path, rejected: Path) -> None:
    """Preserve a report that cannot be used for this run, including symlinks."""
    if os.path.lexists(source):
        rejected.parent.mkdir(parents=True, exist_ok=True)
        source.replace(rejected)


def _finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    task_id: str,
    destination: Path,
    result: TaskResult,
    exit_code: int | None,
    substitute: Callable[[FailureReason | None, str], TaskResult],
) -> TaskResult:
    """Persist and finish only if another process has not already done so."""
    with store.transaction(conn):
        run = store.get_run(conn, run_id)
        if run is not None and run.ended_at is not None:
            try:
                return results.load_result(destination, task_id)
            except results.ReportError:
                return substitute(FailureReason.ABORTED, KILL_SUMMARY)
        try:
            results.write_result(destination, result)
        except Exception:
            try:
                destination.unlink(missing_ok=True)
            except Exception:
                pass
            result = substitute(
                FailureReason.REPORT_MISSING, "결과 파일을 저장하지 못했습니다."
            )
        ended_at = datetime.now(UTC).isoformat()
        store.finish_run(
            conn,
            run_id,
            ended_at=ended_at,
            exit_code=exit_code,
            outcome=result.status,
            failure_reason=result.failure_reason,
        )
        store.transition(
            conn,
            task_id,
            TaskState.RUNNING,
            TaskState.JUDGING,
            actor="rota",
            at=ended_at,
        )
    return result


def run_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    target: Target,
    config: Config,
    paths: TargetPaths,
    environ: Mapping[str, str],
    on_started: Callable[[], None] | None = None,
) -> TaskResult:
    """Run a reserved task to its end, record the result, and move it to judging."""
    task = store.get_task(conn, task_id)
    if (
        task is None
        or task.state is not TaskState.RESERVED
        or not task.worktree
        or not task.test_sha
    ):
        raise RunError("Task must be reserved with a worktree and test commit")
    worktree = Path(task.worktree)
    if not worktree.is_dir():
        raise RunError("Task worktree is not a directory")
    try:
        log_path = next_log_path(paths.logs, task_id)
        label = log_label(log_path, environ)
        spec_text = (paths.tasks / f"{task_id}.md").read_text(encoding="utf-8")
        spec = parse_task(spec_text)
        if spec.id != task_id:
            raise RunError("Task spec id does not match the task")
        if spec.lane is Lane.B:
            base.load_hub_rules(environ)
            proxy.load_proxy_hosts(Path(environ["ROTA_HUB"]))
        else:
            command = lanes.build_command(
                spec=spec,
                spec_text=spec_text,
                worktree=worktree,
                target=target,
                config=config,
                environ=environ,
                log_label=label,
            )
    except (
        OSError,
        UnicodeError,
        TaskFileError,
        lanes.LaneError,
        proxy.ProxyError,
    ) as exc:
        raise RunError("Cannot read or start the task spec") from exc

    def substitute(
        reason: FailureReason | None,
        summary: str,
        status: Outcome = Outcome.FAILED,
    ) -> TaskResult:
        return results.substitute_result(
            task_id=task_id,
            status=status,
            failure_reason=reason,
            summary=summary,
            verification_command=spec.verify,
            log_path=label,
        )

    source = worktree / ".rota-result.json"
    destination = paths.results / f"{task_id}.json"
    rejected = rejected_path(log_path)
    started_at = datetime.now(UTC).isoformat()
    attempt = max(task.attempt, 1)
    with store.transaction(conn):
        store.update_task(conn, task_id, attempt=attempt, at=started_at)
        store.transition(
            conn,
            task_id,
            TaskState.RESERVED,
            TaskState.RUNNING,
            actor="rota",
            at=started_at,
        )
        run_id = store.insert_run(
            conn,
            Run(
                task_id=task_id,
                attempt=attempt,
                lane=spec.lane,
                model=spec.model,
                effort=spec.effort,
                started_at=started_at,
            ),
        )
    process = None
    px: proxy.AllowlistProxy | None = None
    tmpdir: Path | None = None
    proxy_log = log_path.with_suffix(".proxy.log")
    first_finish: tuple[TaskResult, int | None] | None = None

    def finish(result: TaskResult, exit_code: int | None) -> TaskResult:
        nonlocal first_finish
        if first_finish is None:
            first_finish = result, exit_code
        if px is not None:
            px.stop()
            if denials := px.denials():
                note = (
                    f"프록시가 연결 {len(denials)}건을 거부했습니다: "
                    f"{log_label(proxy_log, environ)}"
                )
                result = append_note(result, note)
        return _finish_run(
            conn, run_id, task_id, destination, result, exit_code, substitute
        )

    try:
        if on_started is not None:
            try:
                on_started()
            except Exception:
                pass
        if spec.lane is Lane.B:
            try:
                paths.logs.mkdir(parents=True, exist_ok=True)
                hosts = proxy.load_proxy_hosts(Path(environ["ROTA_HUB"]))
                tmpdir = Path(tempfile.mkdtemp(prefix="rota-codex-")).resolve()
                listener = codex.fake_proxy_listener(environ)
                if listener is None:
                    px = proxy.AllowlistProxy(hosts, proxy_log)
                else:
                    px = proxy.AllowlistProxy(
                        hosts, proxy_log, listener_factory=listener
                    )
                port = px.start()
                command = lanes.build_command(
                    spec=spec,
                    spec_text=spec_text,
                    worktree=worktree,
                    target=target,
                    config=config,
                    environ=environ,
                    log_label=label,
                    codex_sandbox=codex.CodexSandbox(port=port, tmpdir=tmpdir),
                )
            except lanes.LaneError as exc:
                detail = str(exc)[:LANE_ERROR_DETAIL_LIMIT]
                summary = f"{LANE_ERROR_SUMMARY}: {detail}"
                return finish(
                    substitute(FailureReason.ABORTED, summary),
                    None,
                )
            except Exception:
                return finish(
                    substitute(
                        FailureReason.ABORTED,
                        "프록시를 시작하지 못해 Codex를 실행하지 않았습니다.",
                    ),
                    None,
                )
        try:
            paths.logs.mkdir(parents=True, exist_ok=True)
            source.unlink(missing_ok=True)
            with (
                tempfile.TemporaryFile(dir=worktree) as stdin,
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
                stop_process(process)
            result = substitute(
                FailureReason.REPORT_MISSING, "에이전트 실행을 시작하지 못했습니다."
            )
            return finish(result, None)

        timed_out = False
        proxy_stopped = False
        store.set_run_process(
            conn,
            run_id,
            pid=process.pid,
            pid_started_at=process_started_at(process.pid),
        )
        if px is not None:
            deadline = time.monotonic() + task.timeout_sec
            try:
                while True:
                    if not px.alive():
                        stop_process(process)
                        proxy_stopped = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        stop_process(process)
                        timed_out = True
                        break
                    try:
                        process.wait(timeout=min(PROXY_POLL_SEC, remaining))
                    except subprocess.TimeoutExpired:
                        continue
                    proxy_stopped = not px.alive()
                    _send(process.pid, set(), signal.SIGKILL)
                    break
            finally:
                px.stop()
        else:
            try:
                process.wait(timeout=task.timeout_sec)
            except subprocess.TimeoutExpired:
                stop_process(process)
                timed_out = True
            else:
                _send(process.pid, set(), signal.SIGKILL)

        # Collection moves a valid report, so serialize it with kill's finish too.
        with store.transaction(conn):
            run = store.get_run(conn, run_id)
            if run is None:
                raise store.RunNotFoundError(run_id)
            if run.ended_at is not None:
                if run.kill_requested_at is not None:
                    _reject_report(source, rejected)
                return finish(
                    substitute(FailureReason.ABORTED, KILL_SUMMARY),
                    process.returncode,
                )
            try:
                if run.kill_requested_at is not None:
                    _reject_report(source, rejected)
                    result = substitute(FailureReason.ABORTED, KILL_SUMMARY)
                elif timed_out:
                    _reject_report(source, rejected)
                    result = substitute(
                        FailureReason.TIMEOUT, "작업 시간 상한을 초과했습니다."
                    )
                elif proxy_stopped:
                    _reject_report(source, rejected)
                    result = substitute(
                        FailureReason.ABORTED,
                        "프록시가 실행 중에 멈춰 Codex 실행을 중단했습니다.",
                    )
                elif process.returncode < 0:
                    _reject_report(source, rejected)
                    result = substitute(
                        FailureReason.KILLED, "에이전트가 신호로 종료되었습니다."
                    )
                else:
                    try:
                        result = results.collect_result(
                            source, destination, rejected, task_id
                        )
                    except results.ReportError:
                        if lanes.hit_usage_limit(
                            spec.lane,
                            log_path,
                            spec_text=spec_text,
                            config=config,
                            environ=environ,
                        ):
                            result = substitute(
                                None,
                                "에이전트 사용량 한도에 도달했습니다.",
                                Outcome.BLOCKED_QUOTA,
                            )
                        else:
                            result = substitute(
                                FailureReason.REPORT_MISSING,
                                "유효한 결과 보고서를 받지 못했습니다.",
                            )
                    else:
                        if (
                            spec.lane is Lane.B
                            and result.status is Outcome.DONE
                            and codex.command_events(
                                log_path.read_text(encoding="utf-8", errors="replace")
                            )
                            == 0
                        ):
                            result = replace(
                                result,
                                status=Outcome.FAILED,
                                failure_reason=FailureReason.REPORT_MISSING,
                                summary="명령 실행 이벤트가 없어 완료로 보지 않습니다.",
                            )
                        if result.status is Outcome.DONE:
                            violations = gate.check_scope(
                                worktree,
                                since=task.test_sha,
                                main_ref=f"origin/{target.default_branch}",
                                modify=spec.modify,
                                shared_paths=target.shared_paths,
                            )
                            if violations:
                                result = replace(
                                    result,
                                    status=Outcome.FAILED,
                                    failure_reason=FailureReason.OUT_OF_SCOPE,
                                    out_of_scope_changes=tuple(
                                        sorted(
                                            set(violations.test_file_changed)
                                            | set(violations.shared_file_changed)
                                            | set(violations.out_of_scope)
                                        )
                                    ),
                                )
            except Exception:
                result = substitute(
                    FailureReason.REPORT_MISSING, "실행 결과를 분류하지 못했습니다."
                )
            return finish(result, process.returncode)
    except BaseException as exc:
        try:
            if process is not None:
                stop_process(process)
        except Exception as cleanup_error:
            exc.add_note(f"Failed to stop the agent: {cleanup_error}")
        try:
            _reject_report(source, rejected)
        except Exception as cleanup_error:
            exc.add_note(f"Failed to reject the report: {cleanup_error}")
        try:
            with store.transaction(conn):
                run = store.get_run(conn, run_id) if first_finish is not None else None
                if (
                    first_finish is not None
                    and run is not None
                    and run.kill_requested_at is None
                ):
                    finish(*first_finish)
                else:
                    finish(
                        substitute(
                            FailureReason.ABORTED, "에이전트 실행이 중단되었습니다."
                        ),
                        process.returncode if process is not None else None,
                    )
        except Exception as cleanup_error:
            exc.add_note(f"Failed to record the abort: {cleanup_error}")
        raise
    finally:
        try:
            if px is not None:
                px.stop()
        finally:
            if tmpdir is not None:
                shutil.rmtree(tmpdir, ignore_errors=True)
