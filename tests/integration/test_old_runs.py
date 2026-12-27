"""Limits on the size of a run and on the number of runs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request
from scrapy.http import Response

from scrapy_blackbox.limits import LimitStep
from scrapy_blackbox.recorder import Recorder
from scrapy_blackbox.store.runs import list_runs
from tests.conftest import Crawl
from tests.crawling import SiteSpider
from tests.integration.conftest import recorder_settings, recordings
from tests.integration.spiders import BrokenProductSpider, ProductSpider
from tests.recordings import query


@pytest.mark.parametrize("required", [{}, {"*": ["price"]}])
def test_the_last_good_run_survives_many_broken_ones(
    crawl: Crawl, tmp_path: Path, required: dict[str, Any]
) -> None:
    settings = recorder_settings(tmp_path) | {
        "BLACKBOX_KEEP_RUNS": 10,
        "BLACKBOX_REQUIRED_FIELDS": required,
    }
    for _ in range(2):
        crawl(ProductSpider, settings)
    # Runs in the same second have names in random order.
    for number, path in enumerate(sorted(recordings(tmp_path))):
        path.rename(path.with_name(f"2020010{number}.db"))
    for number in range(12):
        crawl(BrokenProductSpider, settings)
        (newest,) = [p for p in recordings(tmp_path) if not p.stem.startswith("202001")]
        newest.rename(newest.with_name(f"202001{number + 10}.db"))

    names = sorted(path.stem for path in recordings(tmp_path))

    # The 10 runs to keep, the one that has just finished, and the good one.
    assert names == ["20200101", *(f"202001{n}" for n in range(11, 22))]


def test_the_folder_of_another_spider_is_left_alone(
    crawl: Crawl, tmp_path: Path
) -> None:
    class OtherSpider(ProductSpider):
        name = "other"

    settings = recorder_settings(tmp_path) | {"BLACKBOX_KEEP_RUNS": 1}
    for spider in (OtherSpider, OtherSpider, ProductSpider, ProductSpider):
        crawl(spider, settings)

    assert len(list_runs(tmp_path / "other")) == 2
    assert len(list_runs(tmp_path / "site")) == 2


class MixedSpider(SiteSpider):
    """Every page is followed by a good and a bad one."""

    async def start(self) -> AsyncIterator[Any]:
        yield Request(self.site.url("/0"), self.parse, cb_kwargs={"number": 0})

    def parse(self, response: Response, number: int) -> Iterator[Any]:
        yield {"number": number}
        yield Request(self.site.url(f"/bad-{number}"), self.parse_bad)
        if number < 11:
            url = self.site.url(f"/{number + 1}")
            yield Request(url, self.parse, cb_kwargs={"number": number + 1})

    def parse_bad(self, response: Response) -> None:
        raise ValueError


@pytest.mark.parametrize(
    ("step", "good", "bad"),
    [
        (LimitStep.NOTHING, "saved", "saved"),
        (LimitStep.GOOD_BODIES, "cap_reached", "saved"),
        (LimitStep.GOOD_REQUESTS, None, "saved"),
        (LimitStep.ALL_BODIES, None, "cap_reached"),
        (LimitStep.EVERYTHING, None, None),
    ],
)
def test_what_each_step_still_saves(
    crawl: Crawl,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: LimitStep,
    good: str | None,
    bad: str | None,
) -> None:
    monkeypatch.setattr("scrapy_blackbox.recorder.limit_step", lambda *_: step)
    settings = {"BLACKBOX_FIRST_N": 0, "BLACKBOX_SAMPLE": 1}

    result = crawl(MixedSpider, recorder_settings(tmp_path) | settings)
    (path,) = recordings(tmp_path)
    (run,) = query(path, "SELECT * FROM run")
    pages = query(path, "SELECT * FROM pages")
    states = {
        is_bad: {p["body_state"] for p in pages if ("bad" in p["url"]) is is_bad}
        for is_bad in (True, False)
    }

    assert len(result.items()) == 12
    assert states[False] == ({good} if good else set())
    assert states[True] == ({bad} if bad else set())
    assert run["limit_step"] == step
    assert run["finish_reason"] == "finished"
    assert caplog.text.count("BLACKBOX_MAX_RUN_MB") == (step > 0)
    if step is LimitStep.EVERYTHING:
        assert json.loads(run["stats_json"])["blackbox/requests_not_recorded"] > 20
    if step in (LimitStep.GOOD_REQUESTS, LimitStep.ALL_BODIES):
        # The chain of a failure is still complete.
        requests = {row["id"]: row for row in query(path, "SELECT * FROM requests")}
        parents = {row["parent_id"] for row in requests.values()} - {None}
        assert parents <= requests.keys()


def test_a_real_run_stays_below_its_limit(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    megabyte = 1024 * 1024
    monkeypatch.setattr("scrapy_blackbox.store.writer.SECONDS_PER_COMMIT", 0.05)

    class LargeItemsSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/0"), cb_kwargs={"number": 0})

        def parse(self, response: Response, number: int) -> Iterator[Any]:
            yield {"text": f"{number} " * 20_000}
            if number < 60:
                url = self.site.url(f"/{number + 1}")
                yield Request(url, cb_kwargs={"number": number + 1})

    settings = {"BLACKBOX_MAX_RUN_MB": 2, "BLACKBOX_FIRST_N": 0}
    result = crawl(LargeItemsSpider, recorder_settings(tmp_path) | settings)
    (path,) = recordings(tmp_path)

    assert len(result.items()) == 61
    assert megabyte < path.stat().st_size < 3 * megabyte
    assert query(path, "SELECT limit_step FROM run") == [
        {"limit_step": LimitStep.GOOD_REQUESTS}
    ]


def test_the_limit_also_drops_the_bodies_of_inline_requests(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class InlineSpider(SiteSpider):
        async def parse(self, response: Response) -> list[Any]:
            await Request(self.site.url("/inline"))
            return [{"a": 1}]

    step = LimitStep.GOOD_BODIES
    monkeypatch.setattr("scrapy_blackbox.recorder.limit_step", lambda *_: step)
    crawl(InlineSpider, recorder_settings(tmp_path) | {"BLACKBOX_BODY": "all"})
    (path,) = recordings(tmp_path)

    states = [row["body_state"] for row in query(path, "SELECT * FROM pages")]
    assert states == ["cap_reached", "cap_reached"]


def test_field_counts_are_saved_during_the_run(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A killed run must not look like a run without items."""
    monkeypatch.setattr("scrapy_blackbox.recorder.SECONDS_BETWEEN_FIELD_STATS", 0)
    monkeypatch.setattr(Recorder, "_save_end_of_run", lambda *_: None)

    class SlowSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(5):
                await asyncio.sleep(0.3)
                yield Request(self.site.url(f"/{number}"))

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"price": 1}

    crawl(SlowSpider, recorder_settings(tmp_path))
    (path,) = recordings(tmp_path)

    (row,) = query(path, "SELECT * FROM field_stats")
    assert (row["items"], row["filled"]) == (5, 5)


def test_good_callbacks_are_saved_with_the_run(crawl: Crawl, tmp_path: Path) -> None:
    crawl(MixedSpider, recorder_settings(tmp_path))
    (path,) = recordings(tmp_path)
    (row,) = query(path, "SELECT good_callbacks_json FROM run")

    # parse_bad always fails.
    assert json.loads(row["good_callbacks_json"]) == ["parse"]


def test_requests_that_still_wait_keep_their_row(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ImpatientSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(10):
                yield Request(self.site.url(f"/{number}"))

    settings = {"CLOSESPIDER_PAGECOUNT": 1, "CONCURRENT_REQUESTS": 1}
    crawl(ImpatientSpider, recorder_settings(tmp_path) | settings)
    (path,) = recordings(tmp_path)
    waiting = query(path, "SELECT * FROM requests WHERE state = 'scheduled'")

    assert waiting
    assert all(row["fingerprint"] for row in waiting)
