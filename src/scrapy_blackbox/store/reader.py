"""Reads recordings."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from scrapy_blackbox.codec import JsonObject
from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.responses import RESPONSE_CLASSES
from scrapy_blackbox.store.schema import SCHEMA_VERSION


class RecordingError(Exception):
    """A recording is missing, damaged, or not a recording."""


PAGES = """
SELECT pages.*, bodies.data AS body, (
    SELECT type FROM errors WHERE page_id = pages.id AND stage = 'callback'
) AS error_type
FROM pages JOIN bodies ON bodies.hash = pages.body_hash
WHERE pages.is_finished AND pages.input_callback IS NOT NULL
ORDER BY pages.id
"""

# Items that another middleware made are not what the callback yielded.
ITEMS = """
SELECT page_id, data_json FROM items
WHERE position IS NOT NULL AND data_json IS NOT NULL
ORDER BY page_id, position
"""


@contextmanager
def open_recording(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a recording for reading. Every problem becomes a RecordingError."""
    # Read-only mode also stops SQLite from creating a file that is missing.
    uri = f"{path.absolute().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            (version,) = connection.execute("PRAGMA user_version").fetchone()
            if version > SCHEMA_VERSION:
                raise ValueError("it was made by a newer version, so upgrade first")
            yield connection
    except (
        sqlite3.Error,
        zlib.error,
        AttributeError,
        LookupError,
        TypeError,
        ValueError,
        RecursionError,
    ) as error:
        raise RecordingError(f"Cannot read the recording {path}: {error}") from error


def load_pages(path: Path) -> list[RecordedPage]:
    """Load every page that a replay can use, in the order they arrived."""
    with open_recording(path) as connection:
        items: dict[int, list[JsonObject]] = {}
        for page_id, data in connection.execute(ITEMS):
            items.setdefault(page_id, []).append(_json_object(data))
        return [
            _to_page(row, items.get(row["id"], [])) for row in connection.execute(PAGES)
        ]


def _to_page(row: Any, items: list[JsonObject]) -> RecordedPage:
    if row["response_class"] not in RESPONSE_CLASSES:
        raise ValueError(f"unknown response class {row['response_class']!r}")
    return RecordedPage(
        url=row["url"],
        status=int(row["status"]),
        response_class=row["response_class"],
        headers=_json_object(row["headers_json"]),
        encoding=row["encoding"],
        body=zlib.decompress(row["body"]),
        callback=row["input_callback"],
        cb_kwargs=_json_object(row["input_kwargs_json"]),
        meta=_json_object(row["input_meta_json"]),
        items=items,
        error_type=row["error_type"],
        replay_problem=row["replay_problem"],
        losses=json.loads(row["losses_json"]),
    )


def _json_object(text: str) -> JsonObject:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("a page has data in the wrong form")
    return data
