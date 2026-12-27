from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.store import PageWriter, load_pages

PAGE = RecordedPage(
    url="http://shop.example/ü",
    status=200,
    content_type="text/html; charset=latin-1",
    encoding="cp1252",
    body=b"\x00\xff price",
    callback="parse_product",
    cb_kwargs={"category": "relays"},
    items=[{"price": 9.5, "tags": ["a"], "stock": None}],
)


def test_pages_survive_a_round_trip_in_order(tmp_path: Path) -> None:
    path = tmp_path / "new-folder" / "run.db"
    writer = PageWriter(path)
    second = RecordedPage("http://b", 404, "", None, b"", "parse", {}, [])
    writer.add(PAGE)
    writer.add(second)
    writer.close()

    assert load_pages(path) == [PAGE, second]


def test_a_page_can_be_read_before_the_writer_closes(tmp_path: Path) -> None:
    writer = PageWriter(tmp_path / "run.db")
    writer.add(PAGE)

    assert load_pages(tmp_path / "run.db") == [PAGE]
    writer.close()


def test_loading_a_missing_file_does_not_create_it(tmp_path: Path) -> None:
    path = tmp_path / "missing.db"

    with pytest.raises(sqlite3.OperationalError):
        load_pages(path)
    assert not path.exists()
