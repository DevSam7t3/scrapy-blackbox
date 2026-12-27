"""Saves recorded pages in a SQLite file and loads them again."""

from __future__ import annotations

import json
import os
import sqlite3
import zlib
from contextlib import closing
from pathlib import Path
from typing import Any

from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.responses import RESPONSE_CLASSES

SCHEMA = """
CREATE TABLE pages (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    status INTEGER NOT NULL,
    response_class TEXT NOT NULL,
    content_type TEXT NOT NULL,
    encoding TEXT,
    body BLOB NOT NULL,
    callback TEXT NOT NULL,
    cb_kwargs_json TEXT NOT NULL,
    meta_json TEXT NOT NULL,
    items_json TEXT NOT NULL,
    losses_json TEXT NOT NULL
)
"""

INSERT = """
INSERT INTO pages (
    url, status, response_class, content_type, encoding, body, callback,
    cb_kwargs_json, meta_json, items_json, losses_json
) VALUES (
    :url, :status, :response_class, :content_type, :encoding, :body, :callback,
    :cb_kwargs_json, :meta_json, :items_json, :losses_json
)
"""


class RecordingError(Exception):
    """A recording is missing, damaged, or not a recording."""


class PageWriter:
    """Writes pages to a new file. Each page is saved as soon as it is added."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Recordings can hold private data, so only their owner may read them.
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        # Without an isolation level every insert is committed at once. Without
        # a timeout, a locked file loses a page instead of pausing the crawl.
        self._connection = sqlite3.connect(path, isolation_level=None, timeout=0)
        self._connection.execute(SCHEMA)

    def add(self, page: RecordedPage) -> None:
        self._connection.execute(
            INSERT,
            {
                "url": page.url,
                "status": page.status,
                "response_class": page.response_class,
                "content_type": page.content_type,
                "encoding": page.encoding,
                "body": zlib.compress(page.body, level=1),
                "callback": page.callback,
                "cb_kwargs_json": json.dumps(page.cb_kwargs),
                "meta_json": json.dumps(page.meta),
                "items_json": json.dumps(page.items),
                "losses_json": json.dumps(page.losses),
            },
        )

    def close(self) -> None:
        self._connection.close()


def load_pages(path: Path) -> list[RecordedPage]:
    """Load every page of a recording, in the order they were saved."""
    # Read-only mode also stops SQLite from creating a file that is missing.
    uri = f"{path.absolute().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute("SELECT * FROM pages ORDER BY id")
            return [_to_page(row) for row in rows]
    except (
        sqlite3.Error,
        zlib.error,
        LookupError,
        TypeError,
        ValueError,
        RecursionError,
    ) as error:
        raise RecordingError(f"Cannot read the recording {path}: {error}") from error


def _to_page(row: Any) -> RecordedPage:
    if row["response_class"] not in RESPONSE_CLASSES:
        raise ValueError(f"unknown response class {row['response_class']!r}")
    items = json.loads(row["items_json"])
    fields = [json.loads(row["cb_kwargs_json"]), json.loads(row["meta_json"])]
    if not isinstance(items, list) or not all(
        isinstance(data, dict) for data in [*items, *fields]
    ):
        raise ValueError("a page has data in the wrong form")
    cb_kwargs, meta = fields
    return RecordedPage(
        url=row["url"],
        status=int(row["status"]),
        response_class=row["response_class"],
        content_type=row["content_type"],
        encoding=row["encoding"],
        body=zlib.decompress(row["body"]),
        callback=row["callback"],
        cb_kwargs=cb_kwargs,
        meta=meta,
        items=items,
        losses=json.loads(row["losses_json"]),
    )
