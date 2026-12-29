"""Warnings about crawls with far fewer items than earlier ones."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any, ClassVar

import pytest
from scrapy import Request
from scrapy.http import Response

from tests.commands import execute
from tests.conftest import Crawl
from tests.crawling import SiteSpider, offline
from tests.integration.conftest import recorder_settings, recordings
from tests.integration.test_field_warnings import warnings_in

KEY = "blackbox/few_items/dict"


class ListSpider(SiteSpider):
    """All items are on one page."""

    n_items: ClassVar[int] = 100

    async def start(self) -> AsyncIterator[Any]:
        yield Request("http://shop.example/list")

    def parse(self, response: Response) -> Iterator[Any]:
        for number in range(self.n_items):
            yield {"number": number + 1}


Run = Callable[..., tuple[Path, dict[str, Any]]]


@pytest.fixture
def run(crawl: Crawl, tmp_path: Path) -> Run:
    """Crawl the list, and return the recording and Scrapy's statistics."""
    numbers = iter(range(100))

    def start(n_items: int, **settings: Any) -> Any:
        spider = type("List", (ListSpider,), {"n_items": n_items})
        known = set(recordings(tmp_path))
        result = crawl(spider, recorder_settings(tmp_path) | offline() | settings)
        (path,) = set(recordings(tmp_path)) - known
        # Runs in the same second have names in random order.
        path = path.rename(path.with_name(f"2020-{next(numbers):02}.db"))
        return path, result.stats

    return start


def test_a_crawl_without_items(run: Run, caplog: pytest.LogCaptureFixture) -> None:
    _, first = run(100)
    assert warnings_in(caplog) == []

    _, broken = run(0)

    assert KEY not in first
    assert (broken[KEY], broken["blackbox/item_warnings"]) == (0, 1)
    message, hint = warnings_in(caplog)
    assert message == "The crawl yielded no dict items, and earlier ones at least 100."
    assert "scrapy blackbox accept site" in hint
    # It never becomes normal by itself.
    assert run(0)[1][KEY] == 0
    assert KEY not in run(100)[1]


def test_a_crawl_with_few_items(run: Run) -> None:
    for _ in range(3):
        assert KEY not in run(100)[1]

    assert KEY not in run(60)[1]
    assert run(29)[1][KEY] == 29


def test_accept_makes_the_number_normal(run: Run, tmp_path: Path) -> None:
    run(100)
    run(0)
    assert execute(tmp_path, "accept", "site") == 0

    assert KEY not in run(0)[1]


def test_both_warnings_have_one_hint(
    run: Run, caplog: pytest.LogCaptureFixture
) -> None:
    def fields(path: Path, name: str) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("UPDATE field_stats SET field = ?", (name,))

    for _ in range(3):
        fields(run(100)[0], "price")
    caplog.clear()
    run(40)

    texts = warnings_in(caplog)
    assert len(texts) == 3
    assert sum("scrapy blackbox accept" in text for text in texts) == 1


@pytest.mark.parametrize(
    "settings",
    [{"BLACKBOX_WATCH_ITEMS": False}, {"CLOSESPIDER_ITEMCOUNT": 1}, {"JOBDIR": "job"}],
)
def test_crawls_that_are_not_checked(
    run: Run, tmp_path: Path, settings: dict[str, Any]
) -> None:
    for _ in range(3):
        run(100)
    if "JOBDIR" in settings:
        settings = {"JOBDIR": str(tmp_path / "job")}

    assert KEY not in run(20, CONCURRENT_REQUESTS=1, **settings)[1]


def test_other_arguments_are_another_crawl(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = ["scrapy", "crawl", "site"]
    monkeypatch.setattr(sys, "argv", whole)
    run(100)
    monkeypatch.setattr(sys, "argv", [*whole, "-a", "category=empty"])
    assert KEY not in run(0)[1]

    monkeypatch.setattr(sys, "argv", whole)
    assert run(0)[1][KEY] == 0


def test_the_runs_with_items_are_kept(run: Run) -> None:
    good = [run(100, BLACKBOX_KEEP_RUNS=3)[0] for _ in range(4)]

    for _ in range(5):
        assert run(20, BLACKBOX_KEEP_RUNS=3)[1][KEY] == 20

    assert [path.exists() for path in good[1:]] == [True, True, True]


def test_the_commands_and_the_report_show_it(
    run: Run, tmp_path: Path, capsys: Any
) -> None:
    run(100)
    path, _ = run(0, BLACKBOX_REPORT="failures", BLACKBOX_EMPTY_IS_FAILURE=False)
    capsys.readouterr()

    execute(tmp_path, "runs", "site")
    assert "few items: dict" in capsys.readouterr().out
    execute(tmp_path, "runs", "site", "--json")
    assert json.loads(capsys.readouterr().out)[0]["few_items"] == ["dict"]

    # The page itself did not fail, but the missing items are reason enough.
    (report,) = path.parent.glob("*.html")
    text = report.read_text(encoding="utf-8")
    assert "Items are missing" in text
    assert "The crawl yielded no dict items. Earlier ones had many more." in text
