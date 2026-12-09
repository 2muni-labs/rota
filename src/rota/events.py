"""Read task state transitions and input waits as JSON Lines."""

import json
import sqlite3
import time
from collections.abc import Callable

PAGE_SIZE = 500


def read_events(
    conn: sqlite3.Connection,
    *,
    since: int,
    target: str | None,
    limit: int | None = None,
) -> list[dict[str, object]]:
    """Return transitions and waits after since in id order, filtered by target.

    A limit keeps only that many events from the start of the id order.
    """
    if limit is not None and limit < 1:
        raise ValueError(f"limit must be at least 1, got {limit}")
    event_target = "CASE WHEN e.kind IS NULL THEN t.target ELSE e.target END"
    query = f"""SELECT e.id, COALESCE(e.kind, 'transition'), e.task_id,
                      {event_target}, e.session_id, e.from_state, e.to_state,
                      e.actor, e.note, e.at
               FROM events AS e LEFT JOIN tasks AS t ON t.id = e.task_id
               WHERE e.id > ? AND (
                   (e.kind IS NULL AND t.id IS NOT NULL)
                   OR e.kind IN ('wait_start', 'wait_end')
               )"""
    parameters: list[object] = [since]
    if target is not None:
        query += f" AND {event_target} = ?"
        parameters.append(target)
    query += " ORDER BY e.id"
    if limit is not None:
        query += " LIMIT ?"
        parameters.append(limit)
    cursor = conn.execute(query, parameters)
    try:
        rows = cursor.fetchall()
    finally:
        cursor.close()
    keys = (
        "id",
        "kind",
        "task_id",
        "target",
        "session_id",
        "from_state",
        "to_state",
        "actor",
        "note",
        "at",
    )
    return [{"schema_version": 2, **dict(zip(keys, row, strict=True))} for row in rows]


def stream(
    conn: sqlite3.Connection,
    write: Callable[[str], None],
    *,
    since: int = 0,
    target: str | None = None,
    follow: bool = False,
    poll_sec: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    stopped: Callable[[], bool] = lambda: False,
) -> int:
    """Write each event as one JSON line and return the last id written."""
    last = since
    while True:
        page_size = PAGE_SIZE
        page = read_events(conn, since=last, target=target, limit=page_size)
        for event in page:
            write(json.dumps(event, ensure_ascii=False) + "\n")
            last = int(event["id"])
        if len(page) == page_size:
            continue
        if not follow or stopped():
            return last
        sleep(poll_sec)
        if stopped():
            return last
