"""Warnings about crawls with far fewer items than earlier ones."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any, ClassVar

import pytest
from scrapy import Request
from scrapy.http import Response

from scrapy_blackbox.recorder import Recorder
from tests.commands import execute
from tests.conftest import Crawl
from tests.crawling import SiteSpider, offline
from tests.integration.conftest import recorder_settings, recordings
from tests.integration.test_field_warnings import warnings_in
from tests.recordings import query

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
    message, hint, advice = warnings_in(caplog)
    assert message == "The crawl yielded no dict items, normally at least 100."
    assert "scrapy blackbox accept site" in hint
    assert "BLACKBOX_WATCH_ITEMS" in advice
    # It never becomes normal by itself.
    assert run(0)[1][KEY] == 0
    assert KEY not in run(100)[1]


def test_a_crawl_with_few_items(run: Run) -> None:
    for _ in range(3):
        assert KEY not in run(100)[1]

    assert KEY not in run(60)[1]
    assert run(29)[1][KEY] == 29


def test_accept_makes_the_number_normal(run: Run, tmp_path: Path, capsys: Any) -> None:
    run(100)
    run(0)
    assert execute(tmp_path, "accept", "site") == 0
    assert "Normal number of items from now on: 0 dict" in capsys.readouterr().out

    # Also after a crawl with items, as for a spider that only yields new ones.
    assert [KEY in run(number)[1] for number in (0, 100, 0)] == [False] * 3

    execute(tmp_path, "accept", "site", "--run", "2020-00", "--json")
    assert json.loads(capsys.readouterr().out)["items"] == {"dict": 100}
    assert KEY in run(0)[1]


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
    assert len(texts) == 4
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


@pytest.fixture
def call_with(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Set the arguments of the spider as on the command line."""

    def set_arguments(*arguments: str) -> None:
        options = [part for each in arguments for part in ("-a", each)]
        monkeypatch.setattr(sys, "argv", ["scrapy", "crawl", "site", *options])

    return set_arguments


def test_other_arguments_are_another_crawl(
    run: Run, call_with: Callable[..., None], caplog: pytest.LogCaptureFixture
) -> None:
    call_with()
    run(100)
    call_with("category=empty")
    with caplog.at_level(logging.INFO, "scrapy_blackbox"):
        assert KEY not in run(0)[1]
    assert "No earlier run had the same arguments" in caplog.text

    call_with()
    assert run(0)[1][KEY] == 0


@pytest.mark.parametrize("argument", ["_job={}", "proxy=user:secret@proxy.example:80"])
def test_arguments_that_are_the_same_crawl(
    run: Run, call_with: Callable[..., None], argument: str
) -> None:
    call_with(argument.format("a1"))
    run(100)
    call_with(argument.format("a2"))

    assert run(0)[1][KEY] == 0


def test_a_spider_that_always_stops_at_a_limit(run: Run) -> None:
    for _ in range(3):
        run(100, CLOSESPIDER_ITEMCOUNT=50)

    # A crawl without items never reaches the limit.
    for _ in range(3):
        assert run(0, CLOSESPIDER_ITEMCOUNT=50)[1][KEY] == 0


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE run SET stats_json = '[]'",
        "UPDATE run SET stats_json = 'x', spider_args_json = '{'",
        "UPDATE field_stats SET items = 'many'",
    ],
)
@pytest.mark.parametrize("watch_fields", [True, False])
def test_a_damaged_earlier_run(run: Run, damage: str, watch_fields: bool) -> None:
    run(100)
    path, _ = run(100)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(damage)

    path, stats = run(0, BLACKBOX_WATCH_FIELDS=watch_fields)

    assert stats[KEY] == 0
    assert query(path, "SELECT finish_reason FROM run") == [
        {"finish_reason": "finished"}
    ]


def test_an_error_in_the_check_does_not_harm_the_recording(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> None:
        raise RuntimeError("a mistake")

    monkeypatch.setattr(Recorder, "_report_few_items", fail)
    path, stats = run(100)

    assert stats["blackbox/internal_errors"] == 1
    assert (
        query(path, "SELECT finish_reason FROM run")[0]["finish_reason"] == "finished"
    )


def test_items_that_were_not_counted(run: Run) -> None:
    run(100)

    assert KEY not in run(100, BLACKBOX_RECORD="none")[1]
    # That run does not say that no items are normal.
    assert run(0)[1][KEY] == 0


def test_a_part_of_a_crawl_does_not_count_as_normal(run: Run, tmp_path: Path) -> None:
    run(100)
    run(3, JOBDIR=str(tmp_path / "job"))

    assert run(0)[1][KEY] == 0


def test_the_runs_with_items_are_kept(run: Run) -> None:
    few = {"BLACKBOX_KEEP_RUNS": 3}
    good = [run(100, **few)[0] for _ in range(4)]

    assert run(20, **few)[1][KEY] == 20
    # Short runs to look for the mistake
    for _ in range(4):
        run(20, CLOSESPIDER_ITEMCOUNT=1, CONCURRENT_REQUESTS=1, **few)
    for _ in range(5):
        assert run(20, **few)[1][KEY] == 20

    assert [path.exists() for path in good[1:]] == [True, True, True]
    # When the items are back, the old runs can go.
    for _ in range(5):
        run(100, **few)
    assert len(recordings(good[0].parent.parent)) <= 5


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
    assert "The crawl yielded no dict items. Normally there are many more." in text
