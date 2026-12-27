from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.store import PageWriter, RecordingError, load_pages

PAGE = RecordedPage(
    url="http://shop.example/ü",
    status=200,
    response_class="HtmlResponse",
    content_type="text/html; charset=latin-1",
    encoding="cp1252",
    body=b"\x00\xff price",
    callback="parse_product",
    cb_kwargs={"category": "relays"},
    items=[{"price": 9.5, "tags": ["a"], "stock": None}],
    meta={"token": "[redacted]"},
    losses=["meta['token']: redacted"],
)


def test_pages_survive_a_round_trip_in_order(tmp_path: Path) -> None:
    path = tmp_path / "new-folder" / "run.db"
    writer = PageWriter(path)
    second = replace(PAGE, url="http://b", encoding=None, body=b"", items=[])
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

    with pytest.raises(RecordingError):
        load_pages(path)
    assert not path.exists()


@pytest.mark.parametrize(
    "damage",
    [
        "body = x'00'",
        "body = 'text'",
        "status = 'x'",
        "response_class = 'os.system'",
        "items_json = '5'",
        "items_json = '[1]'",
        "meta_json = '[]'",
    ],
)
def test_a_damaged_page_names_the_file(tmp_path: Path, damage: str) -> None:
    path = tmp_path / "run.db"
    writer = PageWriter(path)
    writer.add(PAGE)
    writer.close()
    with sqlite3.connect(path) as connection:
        connection.execute(f"UPDATE pages SET {damage}")

    with pytest.raises(RecordingError, match=r"run\.db"):
        load_pages(path)


def test_only_the_owner_can_read_a_recording(tmp_path: Path) -> None:
    path = tmp_path / "run.db"
    PageWriter(path).close()

    assert path.stat().st_mode & 0o777 == 0o600
