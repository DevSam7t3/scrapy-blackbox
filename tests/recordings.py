"""Helpers that make and inspect recordings."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.store.writer import RunWriter

PAGE = RecordedPage(
    url="http://shop.example/ü",
    status=200,
    response_class="HtmlResponse",
    headers={"Content-Type": ["text/html; charset=latin-1"]},
    encoding="cp1252",
    body=b"\x00\xff price",
    callback="parse_product",
    cb_kwargs={"category": "relays"},
    meta={"token": "[redacted]"},
    items=[{"price": 9.5, "tags": ["a"], "stock": None}],
    replay_problem=None,
    losses=["meta['token']: redacted"],
    request_id="1",
    shown_callback="parse_product",
)


def write_pages(path: Path, pages: list[RecordedPage]) -> None:
    writer = RunWriter(path, max_queued_bytes=10**8)
    for page_id, page in enumerate(pages, start=1):
        row = {
            "id": page_id,
            "request_id": str(page_id),
            "url": page.url,
            "status": page.status,
            "headers_json": json.dumps(page.headers),
            "encoding": page.encoding,
            "response_class": page.response_class,
            "input_callback": page.callback,
            "input_meta_json": json.dumps(page.meta),
            "input_kwargs_json": json.dumps(page.cb_kwargs),
            "reasons_json": "[]",
            "is_finished": True,
            "replay_problem": page.replay_problem,
            "losses_json": json.dumps(page.losses),
        }
        assert isinstance(page.body, bytes)
        assert writer.write_body(row, page.body)
        if page.error is not None:
            error = {"page_id": page_id, "stage": "callback", "type": page.error.type}
            assert writer.write("errors", error)
        for position, item in enumerate(page.items):
            item_row = {
                "page_id": page_id,
                "position": position,
                "data_json": json.dumps(item),
            }
            assert writer.write("items", item_row)
    writer.close()


def query(path: Path, sql: str, *values: Any) -> list[dict[str, Any]]:
    """Read rows from a recording."""
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(sql, values)]


def everything_in(path: Path) -> str:
    """All text in a recording, with the bodies unpacked."""
    tables = query(path, "SELECT name FROM sqlite_master WHERE type = 'table'")
    rows = [query(path, f"SELECT * FROM {table['name']}") for table in tables]
    return repr(rows) + path.read_bytes().decode("latin-1")
