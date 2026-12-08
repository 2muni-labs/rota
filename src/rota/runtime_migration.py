"""One-shot runtime migration for the Rota rename (ADR 0043)."""

import json
import os
import re
import sqlite3
import stat
import tempfile
import tomllib
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from rota import config, models, store

EXIT_CODES: dict[str, int] = {"migrated": 0, "refused": 20, "failed": 70}


@dataclass(frozen=True)
class MigrationReport:
    """Outcome of one migrate_runtime call."""

    outcome: str
    source: str
    destination: str
    old_target: str
    new_target: str
    old_repository: str
    new_repository: str
    backup: str | None
    rows: dict[str, int]
    files: list[str]
    links: int
    worktrees_left: list[str]
    error: str | None


class _Refused(Exception):
    """The runtime does not meet the migration prerequisites."""


def _replace_prefix(value: str, old: str, new: str) -> str:
    if value.startswith(old):
        return new + value[len(old) :]
    return value


@dataclass(frozen=True)
class _Move:
    source: Path
    destination: Path
    old_target: str
    new_target: str
    old_repository: str
    new_repository: str

    def moved_path(self, path: str) -> str:
        path = _replace_prefix(path, f"{self.source}/", f"{self.destination}/")
        return _replace_prefix(
            path,
            f"{self.destination / self.old_target}/",
            f"{self.destination / self.new_target}/",
        )

    def worktree(self, value: object) -> object:
        return self.moved_path(value) if isinstance(value, str) else value

    def url(self, value: object) -> object:
        old = f"https://github.com/{self.old_repository}/"
        if isinstance(value, str) and value[: len(old)].casefold() == old.casefold():
            return f"https://github.com/{self.new_repository}/{value[len(old) :]}"
        return value


def _check_paths(move: _Move) -> None:
    source, destination = move.source, move.destination
    if not destination.is_absolute():
        raise _Refused("Destination must be an absolute path")
    if destination.exists(follow_symlinks=False):
        raise _Refused("Destination already exists")
    if not destination.parent.is_dir():
        raise _Refused("Destination parent must be an existing directory")
    resolved_source, resolved_destination = source.resolve(), destination.resolve()
    if any(
        left.is_relative_to(right) or right.is_relative_to(left)
        for left, right in (
            (source, destination),
            (resolved_source, resolved_destination),
        )
    ):
        raise _Refused("Source and destination must not contain one another")
    if not source.is_dir(follow_symlinks=False):
        raise _Refused("Source home must be a directory")
    if source.stat().st_dev != destination.parent.stat().st_dev:
        raise _Refused("Source and destination must be on the same filesystem")
    if not config.state_db_path(source).is_file(follow_symlinks=False):
        raise _Refused("Source state.db is missing or is not a regular file")
    old_root = config.target_paths(source, move.old_target).root
    config.validate_target_name(move.new_target)
    if move.new_target == move.old_target:
        raise _Refused("New target name must differ from the old target name")
    if not old_root.is_dir(follow_symlinks=False):
        raise _Refused("Old target directory is missing")
    for root in source.iterdir():
        if root.name.casefold() == move.new_target.casefold():
            raise _Refused("New target name is already in use in the source")
        if root.is_dir(follow_symlinks=False) and any((root / "fulltest").glob("wt-*")):
            raise _Refused(f"Fulltest worktree exists under {root}")
    config._validate_github(move.old_repository)
    config._validate_github(move.new_repository)
    if (
        move.old_repository.split("/")[0].casefold()
        != move.new_repository.split("/")[0].casefold()
    ):
        raise _Refused("Repository owner must stay the same")


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _target_tables(conn: sqlite3.Connection) -> Iterator[str]:
    for (table,) in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name"
    ):
        identifier = _identifier(table)
        if any(
            row[1] == "target"
            for row in conn.execute(f"PRAGMA table_info({identifier})")
        ):
            yield table


def _connect(
    db: Path, mode: str = "rw", *, immutable: bool = False
) -> sqlite3.Connection:
    uri = f"{db.absolute().as_uri()}?mode={mode}"
    if immutable:
        uri += "&immutable=1"
    return sqlite3.connect(uri, uri=True, isolation_level=None)


def _check_database(move: _Move) -> None:
    db = config.state_db_path(move.source)
    wal = db.with_suffix(".db-wal")
    journal = db.with_suffix(".db-journal")
    orphaned_wal = wal.exists() and not db.with_suffix(".db-shm").exists()
    # Without a journal, immutable reads leave no SQLite sidecars. An
    # orphaned WAL needs an in-memory index to avoid creating a new SHM file.
    immutable = not (wal.exists() or journal.exists())
    mode = "rw" if orphaned_wal else "ro"
    with closing(_connect(db, mode, immutable=immutable)) as conn:
        if orphaned_wal:
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            conn.execute("PRAGMA locking_mode = EXCLUSIVE")
            conn.execute("PRAGMA query_only = ON")
        tables = tuple(_target_tables(conn))
        for table in tables:
            if conn.execute(
                f"SELECT 1 FROM {_identifier(table)} WHERE target = ? LIMIT 1",
                (move.new_target,),
            ).fetchone():
                raise _Refused("New target name is already in use in state.db")
        if "tracking_targets" in tables:
            row = conn.execute(
                "SELECT repository FROM tracking_targets WHERE target = ?",
                (move.old_target,),
            ).fetchone()
            if row is not None and (
                not isinstance(row[0], str)
                or row[0].casefold() != move.old_repository.casefold()
            ):
                raise _Refused(
                    "Old repository differs from tracking_targets.repository"
                )
        terminal = sorted(models.TERMINAL_STATES)
        placeholders = ", ".join("?" for _ in terminal)
        if conn.execute(
            f"SELECT 1 FROM tasks WHERE state IS NULL OR state NOT IN ({placeholders}) "
            "LIMIT 1",
            terminal,
        ).fetchone():
            raise _Refused("A task is still open")


def _json_object(text: str) -> dict[str, object]:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def _json_edit(
    text: str, edit: Callable[[dict[str, object]], dict[str, object]]
) -> str:
    data = _json_object(text)
    updated = edit(data)
    if data == updated:
        return text
    return json.dumps(updated, indent=2, ensure_ascii=False) + "\n"


def _marker(text: str, move: _Move) -> str:
    repository = tomllib.loads(text).get("github")
    if (
        not isinstance(repository, str)
        or repository.casefold() != move.old_repository.casefold()
    ):
        raise ValueError("Old repository differs from the target marker")
    return f'github = "{move.new_repository}"\n'


def _tracking_input(data: dict[str, object], move: _Move) -> dict[str, object]:
    records = data.get("records")
    if not isinstance(records, dict) or any(
        not isinstance(record, dict) for record in records.values()
    ):
        raise ValueError("Expected a records object containing record objects")
    return data | {
        "target": move.new_target,
        "repository": move.new_repository,
        "records": {
            key: record
            | {
                field: move.url(record[field])
                for field in ("issue_url", "pr_url")
                if field in record
            }
            for key, record in records.items()
        },
    }


def _task_input(text: str, move: _Move) -> str:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "+++":
        raise ValueError("Missing task front matter")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "+++"), None)
    if end is None:
        raise ValueError("Unclosed task front matter")
    front_matter = "".join(lines[1:end])
    data = tomllib.loads(front_matter)
    if data.get("target") == move.old_target:
        assignment = re.compile(
            rf'(?m)^[ \t]*target[ \t]*=[ \t]*"({re.escape(move.old_target)})"'
            r"[ \t]*(?=#|\r?$)"
        )
        for match in assignment.finditer(front_matter):
            start, stop = match.span(1)
            updated = front_matter[:start] + move.new_target + front_matter[stop:]
            # A matching line inside a TOML multiline string is ordinary text.
            if tomllib.loads(updated).get("target") == move.new_target:
                return lines[0] + updated + "".join(lines[end:])
    return text


def _agent_paths(value: object, move: _Move) -> object:
    if isinstance(value, dict):
        return {key: _agent_paths(item, move) for key, item in value.items()}
    if isinstance(value, list):
        return [_agent_paths(item, move) for item in value]
    if isinstance(value, str):
        if value == str(move.source):
            return str(move.destination)
        return _replace_prefix(value, f"{move.source}/", f"{move.destination}/")
    return value


def _prepare_files(move: _Move) -> dict[Path, tuple[bytes, int]]:
    edits: dict[Path, tuple[bytes, int]] = {}

    def prepare(path: Path, relative: Path, edit: Callable[[str], str]) -> None:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return
        except OSError as exc:
            raise _Refused(f"Cannot inspect {path}: {exc}") from exc
        try:
            if not stat.S_ISREG(mode):
                raise ValueError("Expected a regular file")
            original = path.read_bytes()
            updated = edit(original.decode("utf-8")).encode("utf-8")
        except (OSError, ValueError, RecursionError) as exc:
            raise _Refused(f"Cannot read migration input {path}: {exc}") from exc
        if updated != original:
            edits[relative] = (updated, stat.S_IMODE(mode))

    old_root = move.source / move.old_target
    new_root = Path(move.new_target)
    prepare(
        old_root / config.MARKER_FILE,
        new_root / config.MARKER_FILE,
        lambda text: _marker(text, move),
    )
    prepare(
        old_root / "github-tracking.json",
        new_root / "github-tracking.json",
        lambda text: _json_edit(text, lambda data: _tracking_input(data, move)),
    )
    tasks = old_root / "tasks"
    if tasks.is_symlink():
        raise _Refused(f"Task directory must not be a symbolic link: {tasks}")
    if tasks.is_dir():
        try:
            task_files = tuple(tasks.iterdir())
        except OSError as exc:
            raise _Refused(f"Cannot read task directory {tasks}: {exc}") from exc
        for path in task_files:
            if path.name.endswith(".md"):
                prepare(
                    path,
                    new_root / "tasks" / path.name,
                    lambda text: _task_input(text, move),
                )
    prepare(
        move.source / "agents.json",
        Path("agents.json"),
        lambda text: _json_edit(
            text,
            lambda data: {
                key: _agent_paths(value, move) for key, value in data.items()
            },
        ),
    )
    return edits


def _backup_state(source: Path) -> Path:
    db = config.state_db_path(source)
    with closing(_connect(db)) as conn:
        if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise sqlite3.OperationalError("Cannot checkpoint the source database WAL")
        directory = source / "backups"
        directory.mkdir(exist_ok=True)
        if directory.is_symlink():
            raise OSError("Backup directory must not be a symbolic link")
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = directory / f"state.pre-rota-migration.{timestamp}.db"
        with tempfile.TemporaryDirectory(dir=directory) as scratch:
            temporary = Path(scratch) / backup.name
            temporary.touch(mode=0o600)
            temporary.chmod(0o600)
            with closing(sqlite3.connect(temporary)) as copy:
                conn.backup(copy)
            os.replace(temporary, backup)
    return backup.relative_to(source)


def _rewrite_database(move: _Move) -> dict[str, int]:
    counts = {}
    with closing(_connect(config.state_db_path(move.destination))) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.create_function("move_worktree", 1, move.worktree, deterministic=True)
        conn.create_function("move_url", 1, move.url, deterministic=True)
        with store.transaction(conn):
            tables = tuple(_target_tables(conn))
            for table in tables:
                updated = conn.execute(
                    f"UPDATE {_identifier(table)} SET target = ? WHERE target = ?",
                    (move.new_target, move.old_target),
                ).rowcount
                if updated:
                    counts[table] = updated
            conn.execute(
                """UPDATE tasks
                SET worktree = move_worktree(worktree), pr_url = move_url(pr_url)
                WHERE worktree IS NOT move_worktree(worktree)
                   OR pr_url IS NOT move_url(pr_url)"""
            )
            if "tracking_targets" in tables:
                conn.execute(
                    "UPDATE tracking_targets SET repository = ? WHERE target = ?",
                    (move.new_repository, move.new_target),
                )
                conn.execute(
                    """UPDATE tracking_records
                    SET issue_url = move_url(issue_url), pr_url = move_url(pr_url)
                    WHERE issue_url IS NOT move_url(issue_url)
                       OR pr_url IS NOT move_url(pr_url)"""
                )
                _rewrite_verified(conn, move)
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.IntegrityError("Database failed foreign_key_check")
    return counts


def _rewrite_verified(conn: sqlite3.Connection, move: _Move) -> None:
    states = conn.execute(
        "SELECT target, record_id, verified FROM tracking_state "
        "WHERE verified IS NOT NULL"
    ).fetchall()
    for target, record, encoded in states:
        verified = _json_object(encoded)
        url = verified.get("pr_url")
        updated = move.url(url)
        if url != updated:
            verified["pr_url"] = updated
            conn.execute(
                "UPDATE tracking_state SET verified = ? "
                "WHERE target = ? AND record_id = ?",
                (
                    json.dumps(verified, sort_keys=True, ensure_ascii=False),
                    target,
                    record,
                ),
            )


def _replace_file(path: Path, content: bytes, mode: int) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
        temporary = Path(scratch) / path.name
        temporary.write_bytes(content)
        temporary.chmod(mode)
        os.replace(temporary, path)


def _walk_error(error: OSError) -> None:
    raise error


def _links_to_move(move: _Move) -> Iterator[tuple[Path, str]]:
    old_root = str(move.source / move.old_target)
    new_root = str(move.destination / move.new_target)
    for root, directories, files in move.destination.walk(on_error=_walk_error):
        if root.parent == move.destination and "worktrees" in directories:
            directories.remove("worktrees")
        for name in files:
            link = root / name
            if not link.is_symlink():
                continue
            target = os.readlink(link)
            path = Path(target)
            if (
                path.is_absolute()
                and target.startswith(f"{move.source}/")
                and ".." not in path.parts
            ):
                yield link, new_root if target == old_root else move.moved_path(target)


def _worktrees_left(home: Path) -> list[str]:
    worktrees = []
    for root in home.iterdir():
        if not root.is_dir(follow_symlinks=False):
            continue
        directory = root / "worktrees"
        if directory.is_dir(follow_symlinks=False):
            worktrees.extend(
                str(path)
                for path in directory.iterdir()
                if path.is_dir(follow_symlinks=False)
            )
    return sorted(worktrees)


def migrate_runtime(
    *,
    source: Path,
    destination: Path,
    old_target: str,
    new_target: str,
    old_repository: str,
    new_repository: str,
) -> MigrationReport:
    """Move the runtime home and rename a target and its repository."""
    move = _Move(
        source, destination, old_target, new_target, old_repository, new_repository
    )
    home = source
    backup = None
    rows: dict[str, int] = {}
    files: list[str] = []
    links = 0
    worktrees: list[str] = []
    target_renamed = database_committed = False
    error = None
    outcome = "migrated"

    try:
        _check_paths(move)
        edits = _prepare_files(move)
        _check_database(move)
        backup = _backup_state(source)
        os.rename(source, destination)
        home = destination
        os.rename(destination / old_target, destination / new_target)
        target_renamed = True
        rows = _rewrite_database(move)
        database_committed = True

        for path, (content, mode) in sorted(
            edits.items(), key=lambda item: str(item[0])
        ):
            _replace_file(destination / path, content, mode)
            files.append(str(path))
        for link, target in _links_to_move(move):
            with tempfile.TemporaryDirectory(dir=link.parent) as scratch:
                replacement = Path(scratch) / link.name
                replacement.symlink_to(target)
                os.replace(replacement, link)
            links += 1
        worktrees = _worktrees_left(destination)
    except (_Refused, config.ConfigError) as exc:
        outcome, error = "refused", str(exc)
    except (OSError, sqlite3.Error, ValueError, RecursionError) as exc:
        outcome, error = "failed", str(exc)
        if home == destination and not database_committed:
            try:
                if target_renamed:
                    os.rename(destination / new_target, destination / old_target)
                os.rename(destination, source)
                home = source
            except OSError as restore_error:
                error += f". Restoring source failed: {restore_error}"

    return MigrationReport(
        outcome=outcome,
        source=str(source),
        destination=str(destination),
        old_target=old_target,
        new_target=new_target,
        old_repository=old_repository,
        new_repository=new_repository,
        backup=str(home / backup) if backup is not None else None,
        rows=rows,
        files=files,
        links=links,
        worktrees_left=worktrees,
        error=error,
    )
