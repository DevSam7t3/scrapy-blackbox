"""Copies a recording, or a part of it, to a new file.

SQLite makes the copy, because copying the file of an active crawl would lose the
latest data.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from scrapy_blackbox.outcomes import BodyState, State
from scrapy_blackbox.store.reader import ALL_PAGES, PageChoice, open_recording
from scrapy_blackbox.store.schema import TABLES, create_script

# A failed download has no page, so its reason is added here. Attempts that were
# retried are not failures.
CANDIDATES = """
SELECT requests.id, requests.id AS request_id, requests.callback, requests.tags_json,
    requests.state, pages.id AS page_id,
    CASE
        WHEN pages.id IS NOT NULL THEN pages.reasons_json
        WHEN requests.state = 'failed' AND NOT EXISTS (
            SELECT 1 FROM requests AS next
            WHERE next.parent_id = requests.id AND next.kind = 'retry'
        ) THEN '["download_error"]'
        ELSE '[]'
    END AS reasons_json
FROM requests LEFT JOIN pages ON pages.request_id = requests.id
GROUP BY requests.id
ORDER BY requests.t_yielded, requests.id
"""

# What a replay of the chosen pages needs: the requests that their callbacks awaited,
# with every attempt.
AWAITED = """
WITH RECURSIVE awaited(id) AS (
    SELECT requests.id FROM requests JOIN chosen ON requests.parent_id = chosen.id
    WHERE requests.kind = 'inline'
    UNION
    SELECT requests.id FROM requests JOIN awaited ON requests.parent_id = awaited.id
    WHERE requests.kind IN ('retry', 'redirect')
)
INSERT OR IGNORE INTO chosen SELECT id FROM awaited
"""

# The way to the chosen pages. Only the requests and the numbers of their pages.
PARENTS = """
WITH RECURSIVE parents(id) AS (
    SELECT parent_id FROM requests WHERE id IN (SELECT id FROM chosen)
    UNION
    SELECT requests.parent_id FROM requests JOIN parents ON requests.id = parents.id
)
INSERT OR IGNORE INTO parents_of_chosen
SELECT id FROM parents WHERE id IS NOT NULL AND id NOT IN (SELECT id FROM chosen)
"""

COPIES = {
    "run": "",
    "field_stats": "",
    # Also the requests that the chosen callbacks yielded, to compare them.
    "requests": """WHERE id IN (SELECT id FROM chosen)
        OR id IN (SELECT id FROM parents_of_chosen)
        OR parent_id IN (SELECT id FROM chosen)""",
    "pages": """WHERE request_id IN (SELECT id FROM chosen)
        OR request_id IN (SELECT id FROM parents_of_chosen)""",
    "items": "WHERE request_id IN (SELECT id FROM chosen)",
    "errors": "WHERE request_id IN (SELECT id FROM chosen)",
    "bodies": """WHERE hash IN (
        SELECT body_hash FROM pages WHERE request_id IN (SELECT id FROM chosen))""",
}

# These requests never got to the download, so they are only exported by name.
NOT_DOWNLOADED = (State.YIELDED, State.SCHEDULED, State.DROPPED, State.OFFSITE)


# A statistic that only an export of chosen pages has.
EXPORTED_REQUESTS = "blackbox/exported_requests"


# Requests that a callback awaited, or that Scrapy made for itself, such as robots.txt.
WITHOUT_CALLBACK = "NO_CALLBACK"


class ExportError(Exception):
    """The new file cannot be written."""


def export(source: Path, target: Path, choice: PageChoice = ALL_PAGES) -> int:
    """Write the chosen pages with everything that belongs to them.

    Returns the number of chosen requests. If that is 0, no file is written.
    """
    # The final name only appears when the file is complete.
    target = target.absolute()
    if target.is_dir():
        raise ExportError(f"{target} is a folder")
    unfinished = target.with_name(f".{target.name}.{uuid4().hex[:8]}.part")
    try:
        # Recordings can hold private data, so only their owner may read them.
        os.close(os.open(unfinished, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except OSError as error:
        raise ExportError(f"Cannot write {target}: {error.strerror}") from error
    try:
        with open_recording(source) as connection:
            ids = _choose(connection, choice)
            if ids:
                try:
                    if choice == ALL_PAGES:
                        connection.execute("VACUUM INTO ?", [str(unfinished)])
                        _remove_code(unfinished)
                    else:
                        _copy(connection, unfinished, ids)
                except sqlite3.OperationalError as error:
                    raise ExportError(f"Cannot write {target}: {error}") from error
        if ids:
            _publish(unfinished, target)
        return len(ids)
    finally:
        for suffix in ("", "-journal"):
            Path(f"{unfinished}{suffix}").unlink(missing_ok=True)


def _publish(unfinished: Path, target: Path) -> None:
    try:
        # Unlike a rename, this never replaces a file.
        os.link(unfinished, target)
    except FileExistsError:
        raise ExportError(f"{target} exists already") from None
    except OSError:
        # Not every file system has links.
        if target.exists():
            raise ExportError(f"{target} exists already") from None
        os.replace(unfinished, target)


def _choose(connection: sqlite3.Connection, choice: PageChoice) -> list[str]:
    rows = connection.execute(CANDIDATES).fetchall()
    if choice.request_ids is None:
        rows = [
            row
            for row in rows
            if row["callback"] != WITHOUT_CALLBACK
            and (row["page_id"] is not None or row["state"] not in NOT_DOWNLOADED)
        ]
    return choice.select(rows)


def _remove_code(path: Path) -> None:
    """Remove triggers and views, which only a manipulated recording has."""
    with closing(sqlite3.connect(path)) as connection, connection:
        found = connection.execute(
            "SELECT type, name FROM sqlite_master WHERE type IN ('trigger', 'view')"
        ).fetchall()
        for kind, name in found:
            quoted = name.replace('"', '""')
            connection.execute(f'DROP {kind} IF EXISTS "{quoted}"')


def _copy(connection: sqlite3.Connection, target: Path, ids: Iterable[str]) -> None:
    connection.execute("ATTACH ? AS export", [str(target)])
    connection.execute("CREATE TEMP TABLE chosen (id TEXT PRIMARY KEY)")
    connection.execute("CREATE TEMP TABLE parents_of_chosen (id TEXT PRIMARY KEY)")
    for statement in create_script(schema="export").split(";\n"):
        connection.execute(statement)
    connection.commit()
    # In one transaction, so that a crawl cannot add rows between two tables.
    connection.execute("BEGIN")
    connection.executemany("INSERT INTO chosen VALUES (?)", [(each,) for each in ids])
    connection.execute(AWAITED)
    connection.execute(PARENTS)
    for table, condition in COPIES.items():
        # A recording of an earlier version can have fewer columns.
        known = {
            row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
        }
        columns = ", ".join(name for name in TABLES[table] if name in known)
        connection.execute(
            f"INSERT INTO export.{table} ({columns}) "
            f"SELECT {columns} FROM main.{table} {condition}"
        )
    connection.execute(
        "UPDATE export.pages SET body_hash = NULL, body_state = ? "
        "WHERE request_id IN (SELECT id FROM parents_of_chosen)",
        [BodyState.NOT_EXPORTED],
    )
    connection.execute(
        "UPDATE export.run SET stats_json = "
        "json_set(CASE WHEN json_valid(stats_json) THEN stats_json ELSE '{}' END, "
        "?, (SELECT COUNT(*) FROM chosen))",
        [f'$."{EXPORTED_REQUESTS}"'],
    )
    connection.commit()
    connection.execute("DETACH export")
