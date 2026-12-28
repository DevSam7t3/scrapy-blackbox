from __future__ import annotations

import sqlite3
import time
from typing import Any

import pytest

from scrapy_blackbox.commands.slow import seconds_text
from scrapy_blackbox.store.schema import create_script
from scrapy_blackbox.timing import (
    CrawlTimes,
    Stage,
    Times,
    length,
    measure,
    subtract,
    union,
)


def crawl(rows: list[dict[str, Any]], total: float | None) -> CrawlTimes:
    """Measure a crawl. Each row has the times of a request and of its page."""
    with sqlite3.connect(":memory:") as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript(create_script())
        for number, row in enumerate(rows, start=1):
            page = {
                name: row.pop(name)
                for name in ("t_received", "t_settled", "callback_ms")
                if name in row
            }
            pipeline_ms = row.pop("pipeline_ms", None)
            request = {
                "id": str(number),
                "url": "http://a.example/",
                "callback": "parse",
            }
            insert(connection, "requests", request | row)
            if page:
                page_row = {"id": number, "request_id": request["id"]}
                insert(connection, "pages", page_row | page)
            if pipeline_ms is not None:
                item = {"page_id": number, "pipeline_ms": pipeline_ms}
                insert(connection, "items", item)
        return measure(connection, total)


def insert(connection: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    marks = ", ".join("?" * len(row))
    sql = f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})"
    connection.execute(sql, list(row.values()))


def request(reached: float, end: float, seconds: float | None = None) -> dict[str, Any]:
    """A download that ran for the last seconds until its end."""
    started = None if seconds is None else end - seconds
    times = {"t_scheduled": reached, "t_reached": reached}
    return times | {"t_started": started, "t_left": end}


def page(start: float, end: float, callback: float = 0, pipeline: float = 0) -> Any:
    return {
        "t_received": start,
        "t_settled": end,
        "callback_ms": callback * 1000,
        "pipeline_ms": pipeline * 1000,
    }


def test_the_percentile_ignores_a_single_exception() -> None:
    times = Times.of([*range(1, 100), 1000])

    assert (times.count, times.median, times.slowest) == (100, 50.5, 95)


def test_spans() -> None:
    assert union([(3, 5), (1, 2), (4, 6)]) == [(1, 2), (3, 6)]
    assert subtract([(0, 10)], [(1, 2), (4, 5), (9, 12)]) == [(0, 1), (2, 4), (5, 9)]
    assert subtract([(0, 1), (2, 3)], [(0, 3)]) == []


def test_parallel_downloads_do_not_hide_a_slow_callback() -> None:
    # 10 downloads of 10 seconds, that only wait for 9 seconds of callbacks.
    rows = [request(0, 10, 10) | page(n, n + 1, callback=0.9) for n in range(10)]

    times = crawl(rows, 10)

    assert times.stages[Stage.SERVER].total == 100
    assert times.bottleneck is Stage.CALLBACK
    assert times.parallel_downloads == 10


def test_async_pipelines_do_not_stop_a_slow_server() -> None:
    rows = [request(0, 10, 10) | page(5, 9, pipeline=4) for _ in range(10)]

    assert crawl(rows, 10).bottleneck is Stage.SERVER


def test_items_that_wait_for_each_other_are_not_parallel() -> None:
    # A pipeline blocks for one second for each item, and they all enter it at once.
    rows = [request(0, 16, 16) | page(0, n, pipeline=n) for n in range(1, 17)]

    times = crawl(rows, 16)

    assert times.bottleneck is Stage.PIPELINES
    assert times.explained[Stage.PIPELINES] == 16


def test_items_of_one_page_that_wait_for_each_other() -> None:
    # Ten items take 0.1 seconds each, so the last one is done after one second.
    rows = [request(0, 9, 9) | page(n, n + 1, pipeline=5.5) for n in range(9)]

    assert crawl(rows, 9).bottleneck is Stage.PIPELINES


def test_waiting_for_a_turn_is_not_the_server() -> None:
    times = crawl([request(0, n, 0.3) for n in range(1, 11)], 10)

    assert times.bottleneck is Stage.TURN


def test_an_awaited_download_is_no_time_of_the_callback() -> None:
    awaited = request(1, 6, 5) | {"kind": "inline", "parent_id": "1"}
    times = crawl([request(0, 1, 1) | page(1, 6.1, callback=5.1), awaited], 6.1)

    assert times.stages[Stage.CALLBACK].total == pytest.approx(0.1)
    assert times.bottleneck is Stage.SERVER


def test_a_crawl_that_waits_for_something_else() -> None:
    assert crawl([request(0, 1, 1)], 60).bottleneck is None


def test_a_crawl_that_never_ended_lasts_until_its_last_moment() -> None:
    assert crawl([request(0, 7, 1)], None).total == 7


def test_the_attempts_of_an_awaited_download_are_no_time_of_the_callback() -> None:
    first = request(1, 3) | {"kind": "inline", "parent_id": "1"}
    second = request(3, 5, 2) | {"kind": "retry", "parent_id": "2"}
    times = crawl([request(0, 1, 1) | page(1, 5, callback=4.0), first, second], 5)

    assert times.stages[Stage.CALLBACK].total == 0


def test_many_waiting_requests_do_not_hide_a_slow_server() -> None:
    # Eight of sixteen always run, as with the default settings.
    rows = [request(n // 8, n // 8 + 2, 1) for n in range(80)]

    times = crawl(rows, 11)

    assert times.bottleneck is Stage.SERVER
    assert times.explained[Stage.SERVER] == 10
    assert times.has_waiting_requests


def test_many_spans_are_quick() -> None:
    spans = [(float(n), n + 0.5) for n in range(100_000)]

    start = time.perf_counter()
    assert length(subtract(spans, [(s + 0.1, e) for s, e in spans])) > 0

    assert time.perf_counter() - start < 2


def test_retries_are_counted() -> None:
    again = request(3, 4, 1) | {"kind": "retry", "parent_id": "1"}
    times = crawl([request(0, 3), again], 4)

    assert (times.retried.count, times.retried.total) == (1, 3)
    assert times.is_mostly_retries


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "0 ms"),
        (0.0004, "< 1 ms"),
        (0.25, "250 ms"),
        (0.9999, "1.0 s"),
        (59.96, "1 min 0 s"),
        (7384, "2 h 3 min"),
    ],
)
def test_seconds_for_people(seconds: float, text: str) -> None:
    assert seconds_text(seconds) == text
