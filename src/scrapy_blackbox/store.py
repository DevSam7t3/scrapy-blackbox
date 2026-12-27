"""Saves recorded pages in a SQLite file and loads them again."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from scrapy_blackbox.pages import RecordedPage

SCHEMA = """
CREATE TABLE pages (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    status INTEGER NOT NULL,
    content_type TEXT NOT NULL,
    encoding TEXT,
    body BLOB NOT NULL,
    callback TEXT NOT NULL,
    cb_kwargs_json TEXT NOT NULL,
    items_json TEXT NOT NULL
)
"""

COLUMNS = (
    "url, status, content_type, encoding, body, callback, cb_kwargs_json, items_json"
)


class PageWriter:
    """Writes pages to a new file. Each page is saved as soon as it is added."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # No isolation level means that every insert is committed at once.
        self._connection = sqlite3.connect(path, isolation_level=None)
        self._connection.execute(SCHEMA)

    def add(self, page: RecordedPage) -> None:
        self._connection.execute(
            f"INSERT INTO pages ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                page.url,
                page.status,
                page.content_type,
                page.encoding,
                zlib.compress(page.body, level=1),
                page.callback,
                json.dumps(page.cb_kwargs),
                json.dumps(page.items),
            ),
        )

    def close(self) -> None:
        self._connection.close()


def load_pages(path: Path) -> list[RecordedPage]:
    """Load every page of a recording, in the order they were saved."""
    return list(_read_pages(path))


def _read_pages(path: Path) -> Iterator[RecordedPage]:
    # Read-only mode also stops SQLite from creating a file that is missing.
    uri = f"{path.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        for row in connection.execute(f"SELECT {COLUMNS} FROM pages ORDER BY id"):
            url, status, content_type, encoding, body, callback, kwargs, items = row
            yield RecordedPage(
                url=url,
                status=status,
                content_type=content_type,
                encoding=encoding,
                body=zlib.decompress(body),
                callback=callback,
                cb_kwargs=json.loads(kwargs),
                items=json.loads(items),
            )
