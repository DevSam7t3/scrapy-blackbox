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
from scrapy.exceptions import DropItem
from scrapy.http import Response

from scrapy_blackbox.limits import LimitStep
from scrapy_blackbox.recorder import Recorder
from scrapy_blackbox.store.runs import (
    _runs_with_normal_counts,
    list_runs,
)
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

    path, broken = run(0)
    (row,) = query(path, "SELECT run_id FROM run")

    assert KEY not in first
    assert (broken[KEY], broken["blackbox/item_warnings"]) == (0, 1)
    message, hint, advice = warnings_in(caplog)
    assert message == "The crawl yielded no dict items, normally at least 100."
    assert f"scrapy blackbox accept site --run {row['run_id']}" in hint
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


def test_accept_is_for_one_kind_of_crawl(
    run: Run, call_with: Callable[..., None], tmp_path: Path, capsys: Any
) -> None:
    def crawl_all(*numbers: int) -> list[bool]:
        found = []
        for category, number in enumerate(numbers):
            call_with(f"c={category}")
            found.append(KEY in run(number)[1])
        return found

    crawl_all(100, 100, 100)
    assert crawl_all(0, 0, 100) == [True, True, False]
    # The newest run belongs to another category, so the hint names the right one.
    execute(tmp_path, "accept", "site", "--run", "2020-03")
    assert "with the same arguments" in capsys.readouterr().out

    assert crawl_all(0, 0, 100) == [False, True, False]
    execute(tmp_path, "accept", "site", "--run", "2020-07")
    assert crawl_all(0, 0, 0) == [False, False, True]


def test_the_runs_of_each_kind_of_crawl_are_kept(
    run: Run, call_with: Callable[..., None], tmp_path: Path
) -> None:
    paths = {}
    for category in "ab":
        call_with(f"c={category}")
        paths[category] = run(100)[0]
        assert run(0)[1][KEY] == 0
    call_with()
    for _ in range(4):
        run(100, BLACKBOX_KEEP_RUNS=1)
    assert all(path.exists() for path in paths.values())

    # Nothing is missing any more in the category that was accepted.
    execute(tmp_path, "accept", "site", "--run", "2020-01")
    runs = list_runs(paths["a"].parent)
    protected = {Path(str(run)).stem for run in _runs_with_normal_counts(runs)}
    assert protected == {"2020-02", "2020-03"}


def test_kinds_can_be_accepted_in_any_order(
    run: Run, call_with: Callable[..., None], tmp_path: Path
) -> None:
    def rename_price() -> None:
        for path in recordings(tmp_path):
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("UPDATE field_stats SET field = 'price'")

    lost = "blackbox/dropped_field/parse/dict/price"
    call_with("c=1")
    run(100)
    run(0)
    call_with("c=2")
    run(100)
    rename_price()
    assert run(100)[1][lost] == 0

    execute(tmp_path, "accept", "site", "--run", "2020-03")
    execute(tmp_path, "accept", "site", "--run", "2020-01")

    # The lost field is still accepted.
    assert lost not in run(100)[1]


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


@pytest.mark.parametrize("method", ["_report_few_items", "_kind_of_crawl"])
def test_an_error_in_the_check_does_not_harm_the_recording(
    run: Run, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    def fail(*_: object) -> None:
        raise RuntimeError("a mistake")

    monkeypatch.setattr(Recorder, method, fail)
    path, stats = run(100)

    assert stats["blackbox/internal_errors"] == 1
    assert (
        query(path, "SELECT finish_reason FROM run")[0]["finish_reason"] == "finished"
    )


class DropAll:
    def process_item(self, item: Any) -> Any:
        raise DropItem("known already")


@pytest.mark.parametrize("pipelines", [{}, {DropAll: 1}])
def test_items_that_were_not_counted(
    run: Run, caplog: pytest.LogCaptureFixture, pipelines: dict[Any, int]
) -> None:
    run(100)
    settings = {"BLACKBOX_RECORD": "none", "ITEM_PIPELINES": pipelines}
    with caplog.at_level(logging.INFO, "scrapy_blackbox"):
        assert KEY not in run(100, **settings)[1]

    assert "Not all items were counted" in caplog.text
    # That run does not say that no items are normal.
    assert run(0)[1][KEY] == 0


class FailAll:
    def process_item(self, item: Any) -> Any:
        raise ValueError("a mistake in the pipeline")


def test_a_recorder_that_was_turned_off(
    run: Run, crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class PageSpider(ListSpider):
        """One item on each page, so that the recorder stops in the middle."""

        n_items = 1

        async def start(self) -> AsyncIterator[Any]:
            for number in range(50):
                yield Request(f"http://shop.example/{number}")

    for _ in range(3):
        run(100)
    stop = LimitStep.EVERYTHING
    monkeypatch.setattr("scrapy_blackbox.recorder.limit_step", lambda *_: stop)

    # Scrapy does not count items with an error, so it cannot tell either.
    settings = {"ITEM_PIPELINES": {FailAll: 1}, "CONCURRENT_REQUESTS": 1}
    result = crawl(PageSpider, recorder_settings(tmp_path) | offline() | settings)

    assert result.stats["response_received_count"] == 50
    assert KEY not in result.stats


def test_a_class_name_cannot_control_the_terminal(
    crawl: Crawl, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    item_class = type("Item\x1b[31m\nWARNING", (dict,), {})

    class OddSpider(ListSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            for item in super().parse(response):
                yield item_class(item)

    settings = recorder_settings(tmp_path) | offline()
    crawl(OddSpider, settings)
    crawl(type("Empty", (OddSpider,), {"n_items": 0}), settings)

    text = next(text for text in warnings_in(caplog) if "yielded no" in text)
    assert text.isprintable()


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
