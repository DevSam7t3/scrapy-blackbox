"""How an item can be followed through the pipelines."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from typing import Any

import pytest
from scrapy import Request, Spider, signals
from scrapy.crawler import Crawler
from scrapy.exceptions import DropItem
from scrapy.http import Response

from tests.conftest import Crawl
from tests.crawling import SiteSpider

ITEMS_PER_PAGE = 20

current_item: ContextVar[int | None] = ContextVar("current_item", default=None)


class ManyItemsSpider(SiteSpider):
    async def start(self) -> AsyncIterator[Any]:
        yield {"number": 0}
        for page in range(3):
            yield Request(self.site.url(f"/{page}"), cb_kwargs={"page": page})

    def parse(self, response: Response, page: int) -> Iterator[Any]:
        for position in range(ITEMS_PER_PAGE):
            yield {"number": 1 + page * ITEMS_PER_PAGE + position}


class MarkItemPipeline:
    def process_item(self, item: Any) -> Any:
        current_item.set(item["number"])
        return item


class AsyncPipeline:
    """Finishes items out of order and drops every third one."""

    async def process_item(self, item: Any) -> Any:
        await asyncio.sleep(0.01 * (item["number"] % 5))
        return drop_every_third(item)


class SyncPipeline:
    def process_item(self, item: Any) -> Any:
        return drop_every_third(item)


def drop_every_third(item: Any) -> Any:
    if item["number"] % 3 == 0:
        raise DropItem("every third item")
    return dict(item)


class ReadItemExtension:
    """Compares the marked item with the one each signal reports."""

    links: list[tuple[int, int | None]]

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> ReadItemExtension:
        extension = cls()
        for signal in (signals.item_scraped, signals.item_dropped, signals.item_error):
            crawler.signals.connect(extension.read, signal=signal)
        return extension

    def read(self, item: Any) -> None:
        self.links.append((item["number"], current_item.get()))


def crawl_and_link(
    crawl: Crawl, spider: type[Spider], settings: dict[str, Any]
) -> list[tuple[int, int | None]]:
    found: list[tuple[int, int | None]] = []

    class Extension(ReadItemExtension):
        links = found

    crawl(spider, {"EXTENSIONS": {Extension: 1}, **settings})
    return sorted(found)


@pytest.mark.parametrize("pipeline", [AsyncPipeline, SyncPipeline])
def test_a_mark_from_the_first_pipeline_reaches_the_item_signals(
    crawl: Crawl, pipeline: type
) -> None:
    links = crawl_and_link(
        crawl,
        ManyItemsSpider,
        {"ITEM_PIPELINES": {MarkItemPipeline: -1, pipeline: 1}},
    )

    assert links == [(n, n) for n in range(1 + 3 * ITEMS_PER_PAGE)]


def test_the_mark_is_correct_for_replaced_items_and_errback_items(
    crawl: Crawl,
) -> None:
    class ReplaceItems:
        async def process_spider_output(
            self, response: Response | None, result: AsyncIterator[Any]
        ) -> AsyncIterator[Any]:
            async for item in result:
                yield {"number": item["number"] + 100}

    class Spider(ManyItemsSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/missing"), errback=self.on_error)
            yield Request(self.site.url("/product"), cb_kwargs={"page": 0})

        def on_error(self, failure: Any) -> Iterator[Any]:
            yield {"number": 0}

    links = crawl_and_link(
        crawl,
        Spider,
        {
            "ITEM_PIPELINES": {MarkItemPipeline: -1, AsyncPipeline: 1},
            "SPIDER_MIDDLEWARES": {ReplaceItems: 500},
        },
    )

    assert links == [(n, n) for n in range(100, 101 + ITEMS_PER_PAGE)]


def test_a_lower_negative_order_runs_first(crawl: Crawl) -> None:
    calls: list[str] = []

    class UserPipeline:
        def process_item(self, item: Any) -> Any:
            calls.append("user")
            return item

    class FirstPipeline:
        def process_item(self, item: Any) -> Any:
            calls.append("first")
            return item

    class Spider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {}

    crawl(Spider, {"ITEM_PIPELINES": {UserPipeline: -500, FirstPipeline: -501}})

    assert calls == ["first", "user"]


def test_item_scraped_reports_the_object_the_last_pipeline_returned(
    crawl: Crawl,
) -> None:
    original = {"name": "Relay"}

    class CopyPipeline:
        def process_item(self, item: Any) -> Any:
            return dict(item)

    class Spider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield original

    (item,) = crawl(Spider, {"ITEM_PIPELINES": {CopyPipeline: 1}}).items()

    assert item == original
    assert item is not original
