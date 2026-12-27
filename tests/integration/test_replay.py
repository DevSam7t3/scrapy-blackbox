"""Record a crawl of the local site, then replay it without the network."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest
from scrapy import Request, Spider, signals
from scrapy.core.scheduler import Scheduler
from scrapy.crawler import Crawler
from scrapy.exceptions import CloseSpider, DontCloseSpider
from scrapy.http import Response
from scrapy.linkextractors import LinkExtractor
from scrapy.spiders import CrawlSpider, Rule

from scrapy_blackbox.compare import Outcome
from tests.conftest import Crawl
from tests.crawling import SiteSpider
from tests.integration.conftest import Record, Replay, recorder_settings, recordings
from tests.integration.spiders import BrokenProductSpider, ProductSpider
from tests.recordings import PAGE, write_pages


@dataclass
class PartialItem:
    name: str
    price: Decimal


def test_an_unchanged_spider_gives_the_same_items(
    record: Record, replay_offline: Replay
) -> None:
    (result,) = replay_offline(ProductSpider, record(ProductSpider))

    assert result.outcome is Outcome.SAME
    assert result.items == [{"name": "Relay", "price": "9.50"}]


def test_a_selector_that_stops_matching_is_broken(
    record: Record, replay_offline: Replay
) -> None:
    (result,) = replay_offline(BrokenProductSpider, record(ProductSpider))

    assert result.outcome is Outcome.BROKEN
    assert result.comparison.emptied_fields == ["price"]


def test_a_repaired_selector_is_fixed(record: Record, replay_offline: Replay) -> None:
    (result,) = replay_offline(ProductSpider, record(BrokenProductSpider))

    assert result.outcome is Outcome.FIXED
    assert result.comparison.filled_fields == ["price"]


def test_a_callback_that_now_fails_is_broken(
    record: Record, replay_offline: Replay
) -> None:
    class FailingSpider(ProductSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield from super().parse(response)
            raise ValueError("bad price")

    (result,) = replay_offline(FailingSpider, record(ProductSpider))

    assert result.outcome is Outcome.BROKEN
    assert result.error == "ValueError('bad price')"


def test_a_renamed_callback_cannot_be_replayed(
    record: Record, replay_offline: Replay
) -> None:
    class OldSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), callback=self.parse_old)

        def parse_old(self, response: Response) -> Iterator[Any]:
            yield from self.parse(response)

    (result,) = replay_offline(ProductSpider, record(OldSpider))

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error == "the spider has no method 'parse_old'"


def test_an_inline_request_cannot_be_replayed(
    record: Record, replay_offline: Replay
) -> None:
    class InlineSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            # Copied meta must not make replay serve the parent page again.
            inline = await Request(self.site.url("/inline"), meta=response.meta)
            yield {"url": inline.url}

    (result,) = replay_offline(InlineSpider, record(InlineSpider))

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error
    assert "/inline> is not in the recording" in result.error


def test_start_pipelines_and_new_requests_do_not_run(
    record: Record, replay_offline: Replay
) -> None:
    calls: list[str] = []

    class Pipeline:
        def process_item(self, item: Any) -> Any:
            calls.append("pipeline")
            return item

    class FollowingSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            calls.append("start")
            yield Request(self.site.url("/product"))

        def parse(self, response: Response) -> Iterator[Any]:
            yield from super().parse(response)
            yield Request(self.site.url("/next"), callback=self.parse_next)

        def parse_next(self, response: Response) -> None:
            calls.append("next")

    path = record(FollowingSpider)
    calls.clear()
    results = replay_offline(FollowingSpider, path, {"ITEM_PIPELINES": {Pipeline: 1}})

    assert "/product" in results[0].page.url
    assert calls.count("start") == calls.count("pipeline") == 0
    assert {result.outcome for result in results} == {Outcome.SAME}


def test_repeated_offsite_and_rejected_pages_reach_their_callback(
    record: Record, replay_offline: Replay
) -> None:
    class RecordedSpider(ProductSpider):
        handle_httpstatus_list: ClassVar[list[int]] = [404]

        async def start(self) -> AsyncIterator[Any]:
            for number in range(2):
                yield Request(
                    self.site.url("/product"),
                    callback=self.parse_numbered,
                    cb_kwargs={"number": number},
                    dont_filter=True,
                )
            yield Request(self.site.url("/missing"))

        def parse_numbered(self, response: Response, number: int) -> Iterator[Any]:
            yield {"number": number}

    class StricterSpider(RecordedSpider):
        allowed_domains = ("elsewhere.example",)
        handle_httpstatus_list: ClassVar[list[int]] = []

    results = replay_offline(StricterSpider, record(RecordedSpider))

    assert len(results) == 3
    assert {result.outcome for result in results} == {Outcome.SAME}


def test_a_project_that_always_records_does_not_record_the_replay(
    record: Record, replay_offline: Replay, tmp_path: Path
) -> None:
    path = record(ProductSpider)

    (result,) = replay_offline(ProductSpider, path, recorder_settings(tmp_path))

    assert result.outcome is Outcome.SAME
    assert recordings(tmp_path) == [path]


def test_close_spider_only_affects_its_own_page(
    record: Record, replay_offline: Replay
) -> None:
    class ManyPagesSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(20):
                yield Request(self.site.url(f"/{number}"))

    class ClosingSpider(ManyPagesSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            if response.url.endswith("/0"):
                raise CloseSpider
            yield from super().parse(response)

    results = replay_offline(ClosingSpider, record(ManyPagesSpider))
    broken = [r.page.url for r in results if r.outcome is Outcome.BROKEN]

    assert len(broken) == 1
    assert broken[0].endswith("/0")
    assert sum(r.outcome is Outcome.SAME for r in results) == 19


def test_an_unchanged_spider_that_closes_itself_is_the_same(
    record: Record, replay_offline: Replay
) -> None:
    class LimitedSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}
            raise CloseSpider("limit")

    (result,) = replay_offline(LimitedSpider, record(LimitedSpider))

    assert result.outcome is Outcome.SAME


def test_a_spider_that_refuses_to_close_still_finishes(
    record: Record, replay_offline: Replay
) -> None:
    class WaitingSpider(ProductSpider):
        @classmethod
        def from_crawler(cls, crawler: Crawler, *args: Any, **kwargs: Any) -> Any:
            spider = super().from_crawler(crawler, *args, **kwargs)
            crawler.signals.connect(spider.wait, signals.spider_idle)
            return spider

        def wait(self) -> None:
            raise DontCloseSpider

    (result,) = replay_offline(WaitingSpider, record(ProductSpider))

    assert result.outcome is Outcome.SAME


def test_the_scheduler_of_the_project_is_not_used(
    record: Record, replay_offline: Replay
) -> None:
    opened: list[Spider] = []

    class SharedScheduler(Scheduler):
        def open(self, spider: Spider) -> Any:
            opened.append(spider)
            return super().open(spider)

    path = record(ProductSpider)
    (result,) = replay_offline(ProductSpider, path, {"SCHEDULER": SharedScheduler})

    assert result.outcome is Outcome.SAME
    assert opened == []


def test_a_callback_that_is_no_longer_a_method_affects_only_its_own_page(
    record: Record, replay_offline: Replay
) -> None:
    class OldSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/old"), callback=self.parse_old, priority=1)
            yield Request(self.site.url("/product"))

        def parse_old(self, response: Response) -> Iterator[Any]:
            yield {}

    class NewSpider(ProductSpider):
        parse_old = "no longer a method"

    outcomes = {
        result.page.callback: result.outcome
        for result in replay_offline(NewSpider, record(OldSpider))
    }

    assert outcomes == {
        "parse_old": Outcome.CANNOT_REPLAY,
        "_parse": Outcome.SAME,
    }


def test_meta_and_arguments_are_restored_with_their_types(
    record: Record, replay_offline: Replay
) -> None:
    class TypedSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(
                self.site.url("/product"),
                meta={"day": date(2026, 12, 27)},
                cb_kwargs={"partial": PartialItem(name="Relay", price=Decimal("9.50"))},
            )

        def parse(self, response: Response, partial: PartialItem) -> Iterator[Any]:
            partial.price += 1
            yield {
                "item": partial,
                "year": response.meta["day"].year,
                "depth": response.meta["depth"],
            }

    (result,) = replay_offline(TypedSpider, record(TypedSpider))

    assert result.outcome is Outcome.SAME
    assert result.items[0]["year"] == 2026
    assert result.page.losses == []


def test_a_difference_is_uncertain_when_a_secret_was_removed(
    record: Record, replay_offline: Replay
) -> None:
    class SecretSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), meta={"token": "secret"})

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"length": len(response.meta["token"])}

    (result,) = replay_offline(SecretSpider, record(SecretSpider))

    assert result.outcome is Outcome.UNCERTAIN
    assert result.page.losses == ["meta['token']: redacted"]


def test_items_with_a_secret_in_a_url_are_the_same(
    record: Record, replay_offline: Replay
) -> None:
    class UrlSpider(SiteSpider):
        start_path = "/product?token=secret"

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"url": response.url, "next": "https://a.example/?token=secret"}

    (result,) = replay_offline(UrlSpider, record(UrlSpider))

    assert result.outcome is Outcome.SAME


def test_a_value_that_cannot_be_saved_is_never_called_the_same(
    record: Record, replay_offline: Replay
) -> None:
    numbers = iter(range(10))

    class ComplexSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"value": complex(next(numbers), 1)}

    (result,) = replay_offline(ComplexSpider, record(ComplexSpider))

    assert result.outcome is Outcome.UNCERTAIN


def test_redaction_settings_can_change_before_a_replay(
    record: Record, replay_offline: Replay
) -> None:
    class UrlSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"next": "/?sid=5"}

    settings = {"BLACKBOX_REDACT_PARAMS": ["sid"]}
    (result,) = replay_offline(UrlSpider, record(UrlSpider), settings)

    assert result.outcome is Outcome.SAME
    assert result.items == [{"next": "/?sid=[redacted]"}]


def test_a_caught_inline_request_still_cannot_be_replayed(
    record: Record, replay_offline: Replay
) -> None:
    class CarefulSpider(SiteSpider):
        async def parse(self, response: Response) -> list[Any]:
            try:
                stock = (await Request(self.site.url("/stock"))).status
            except Exception:
                stock = None
            return [{"stock": stock}]

    (result,) = replay_offline(CarefulSpider, record(CarefulSpider))

    assert result.outcome is Outcome.CANNOT_REPLAY


def test_crawl_spider_start_pages_are_the_same(
    record: Record, replay_offline: Replay
) -> None:
    class LinkSpider(CrawlSpider):
        name = "links"
        rules = (Rule(LinkExtractor()),)

        def __init__(self, site: Any, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.start_urls = [site.url("/product")]

        def parse_start_url(self, response: Response, **kwargs: Any) -> Any:
            return {"url": response.url}

    (result,) = replay_offline(LinkSpider, record(LinkSpider))

    assert result.outcome is Outcome.SAME
    assert len(result.items) == 1


def test_other_middlewares_cannot_disturb_the_recorded_requests(
    record: Record, replay_offline: Replay
) -> None:
    class RebuildRequests:
        async def process_start(self, start: AsyncIterator[Any]) -> AsyncIterator[Any]:
            async for request in start:
                yield request.replace(url=f"{request.url}?rebuilt")

    settings = {"SPIDER_MIDDLEWARES": {RebuildRequests: 10}, "URLLENGTH_LIMIT": 5}

    (result,) = replay_offline(ProductSpider, record(ProductSpider), settings)

    assert result.outcome is Outcome.SAME


def test_replay_does_not_change_the_recorded_arguments(
    record: Record, replay_offline: Replay
) -> None:
    class ChangingSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), cb_kwargs={"tags": []})

        def parse(self, response: Response, tags: list[str]) -> Iterator[Any]:
            tags.append("seen")
            yield {"tags": tags}

    (result,) = replay_offline(ChangingSpider, record(ChangingSpider))

    assert result.outcome is Outcome.SAME
    assert result.page.cb_kwargs == {"tags": []}


def test_an_output_that_is_not_an_item_is_never_called_the_same(
    record: Record, replay_offline: Replay
) -> None:
    class NumberSpider(SiteSpider):
        def parse(self, response: Response) -> Iterable[Any]:
            yield 42

    (result,) = replay_offline(NumberSpider, record(NumberSpider))

    assert result.outcome is Outcome.UNCERTAIN


def test_a_callback_that_failed_before_can_be_fixed(
    record: Record, replay_offline: Replay
) -> None:
    class FailingSpider(ProductSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield from super().parse(response)
            raise ValueError("bad price")

    path = record(FailingSpider)
    (still_failing,) = replay_offline(FailingSpider, path)
    (repaired,) = replay_offline(ProductSpider, path)

    assert still_failing.outcome is Outcome.SAME
    assert repaired.outcome is Outcome.FIXED


class TwoItemsThenError(SiteSpider):
    """The class attributes change what happens after the recording."""

    items = 2
    error: Exception | None = ValueError("bad price")

    def parse(self, response: Response) -> Iterator[Any]:
        for number in range(self.items):
            yield {"number": number}
        if self.error is not None:
            raise self.error


@pytest.mark.parametrize(
    ("items", "error", "outcome"),
    [
        (2, ValueError("again"), Outcome.SAME),
        (2, None, Outcome.FIXED),
        (3, None, Outcome.FIXED),
        (0, None, Outcome.BROKEN),
        (1, ValueError("earlier"), Outcome.BROKEN),
        (2, KeyError("another"), Outcome.BROKEN),
    ],
)
def test_outcomes_for_a_callback_that_failed_before(
    record: Record,
    replay_offline: Replay,
    items: int,
    error: Exception | None,
    outcome: Outcome,
) -> None:
    class Changed(TwoItemsThenError):
        pass

    Changed.items, Changed.error = items, error

    (result,) = replay_offline(Changed, record(TwoItemsThenError))

    assert result.outcome is outcome


def test_an_output_that_was_not_read_to_the_end_makes_a_difference_uncertain(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path
) -> None:
    class StopEarly:
        async def process_spider_output(
            self, response: Response, result: AsyncIterator[Any]
        ) -> AsyncIterator[Any]:
            async for output in result:
                yield output
                return

    class TwoItems(TwoItemsThenError):
        error = None

    settings = recorder_settings(tmp_path) | {"SPIDER_MIDDLEWARES": {StopEarly: 500}}
    crawl(TwoItems, settings)
    (path,) = recordings(tmp_path)

    (result,) = replay_offline(TwoItems, path)

    assert result.outcome is Outcome.UNCERTAIN


def test_a_nested_function_as_callback_gives_the_reason(
    record: Record, replay_offline: Replay
) -> None:
    class NestedSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            def nested(response: Response) -> Iterator[Any]:
                yield {}

            yield Request(self.site.url("/product"), callback=nested)

    (result,) = replay_offline(NestedSpider, record(NestedSpider))

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error == "the callback is not a method of the spider"


def test_response_headers_are_restored_without_secrets(
    record: Record, replay_offline: Replay
) -> None:
    class HeaderSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {
                name: (response.headers.get(name) or b"").decode()
                for name in ("Content-Length", "Set-Cookie")
            }

    (result,) = replay_offline(HeaderSpider, record(HeaderSpider))

    assert result.items[0]["Content-Length"] != ""
    assert result.items[0]["Set-Cookie"] == "[redacted]"


def test_items_that_change_after_they_are_yielded_are_the_same(
    record: Record, replay_offline: Replay
) -> None:
    class ReusingSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            item: dict[str, Any] = {}
            for number in range(3):
                item["number"] = number
                yield item
            item["number"] = None

    (result,) = replay_offline(ReusingSpider, record(ReusingSpider))

    assert result.outcome is Outcome.SAME


def test_meta_does_not_matter_when_the_items_are_the_same(
    record: Record, replay_offline: Replay
) -> None:
    class UnusedMetaSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), meta={"unused": True})

    (result,) = replay_offline(UnusedMetaSpider, record(UnusedMetaSpider))

    assert result.outcome is Outcome.SAME


def test_every_page_gets_a_result_when_the_spider_closes_early(
    record: Record, replay_offline: Replay
) -> None:
    class ManyPagesSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(20):
                yield Request(self.site.url(f"/{number}"))

    class ClosingSpider(ManyPagesSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            engine = self.crawler.engine
            self.closing = asyncio.ensure_future(engine.close_spider_async())
            yield from super().parse(response)

    results = replay_offline(ClosingSpider, record(ManyPagesSpider))
    unfinished = [r for r in results if r.outcome is Outcome.CANNOT_REPLAY]

    assert len(results) == 20
    assert unfinished
    assert "closed early" in str(unfinished[0].error)


def test_the_spider_can_tell_that_it_is_replayed(
    record: Record, replay_offline: Replay
) -> None:
    class CuriousSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"is_replay": self.settings.getbool("BLACKBOX_REPLAY")}

    (result,) = replay_offline(CuriousSpider, record(CuriousSpider))

    assert result.items == [{"is_replay": True}]


class ForbiddenComponent:
    """Stands for a component that could connect to a shared server."""

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Any:
        raise AssertionError("replay must not create this component")

    def __init__(self, *args: Any) -> None:
        raise AssertionError("replay must not create this component")


@pytest.mark.parametrize(
    "settings",
    [
        {"DOWNLOADER": ForbiddenComponent},
        {"DOWNLOADER_MIDDLEWARES": {ForbiddenComponent: 1}},
        {"DOWNLOAD_HANDLERS": {"http": ForbiddenComponent}},
        {"DUPEFILTER_CLASS": ForbiddenComponent},
        {"EXTENSIONS": {ForbiddenComponent: 1}},
        {"ITEM_PIPELINES": {ForbiddenComponent: 1}},
        {"ITEM_PROCESSOR": ForbiddenComponent},
        {"STATS_CLASS": ForbiddenComponent},
    ],
    ids=lambda settings: next(iter(settings)),
)
def test_components_that_could_connect_somewhere_are_not_created(
    record: Record, replay_offline: Replay, settings: dict[str, Any]
) -> None:
    (result,) = replay_offline(ProductSpider, record(ProductSpider), settings)

    assert result.outcome is Outcome.SAME


REPLAY_WITHOUT_REACTOR = """
import asyncio, sys
from pathlib import Path
from scrapy import Spider
from scrapy.settings import Settings
from scrapy_blackbox.replay import replay

class FtpSpider(Spider):
    name = "ftp"
    def parse(self, response):
        yield {"size": len(response.body)}

settings = Settings({"TWISTED_REACTOR_ENABLED": False})
(result,) = asyncio.run(replay(FtpSpider, Path(sys.argv[1]), settings))
print(result.outcome, result.error)
"""


@pytest.mark.parametrize("scheme", ["ftp", "http"])
def test_nothing_is_downloaded_without_a_reactor(tmp_path: Path, scheme: str) -> None:
    """Scrapy adds its own download handlers back in this mode."""
    path = tmp_path / "run.db"
    # Nothing listens on this port, so a download could only fail.
    url = f"{scheme}://127.0.0.1:1/file"
    page = replace(PAGE, url=url, response_class="Response", encoding=None)
    page = replace(page, body=b"1234", callback="parse", cb_kwargs={}, losses=[])
    write_pages(path, [replace(page, items=[{"size": 4}])])
    # A file, because Scrapy reads the source code of callbacks.
    script = tmp_path / "replay_without_reactor.py"
    script.write_text(REPLAY_WITHOUT_REACTOR)

    process = subprocess.run(
        [sys.executable, str(script), str(path)],
        env=os.environ | {"PYTHONPATH": "src"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert process.stdout.strip() == "same None", process.stderr
