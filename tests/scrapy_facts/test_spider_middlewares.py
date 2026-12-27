"""What a spider middleware close to the spider can and cannot see."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

from scrapy import Request
from scrapy.http import Response

from tests.conftest import Crawl
from tests.crawling import SiteSpider

NEAREST_TO_SPIDER = 1100
NEAREST_TO_ENGINE = 1


def test_a_rejected_status_never_reaches_the_middleware(crawl: Crawl) -> None:
    seen: list[int] = []

    class Middleware:
        def process_spider_input(self, response: Response) -> None:
            seen.append(response.status)

    class Spider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/missing"))
            yield Request(self.site.url("/product"))

        def parse(self, response: Response) -> None:
            pass

    result = crawl(Spider, {"SPIDER_MIDDLEWARES": {Middleware: NEAREST_TO_SPIDER}})

    assert len(result.requests("response_received")) == 2
    assert seen == [200]


def test_errback_output_has_no_response_after_a_failed_download(crawl: Crawl) -> None:
    responses: list[Response | None] = []

    class Middleware:
        async def process_spider_output(
            self, response: Response | None, result: AsyncIterator[Any]
        ) -> AsyncIterator[Any]:
            async for output in result:
                responses.append(response)
                yield output

    class Spider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request("http://127.0.0.1:1/", errback=self.on_error)

        def on_error(self, failure: Any) -> Iterator[Request]:
            yield Request(self.site.url("/fallback"))

    result = crawl(
        Spider,
        {
            "SPIDER_MIDDLEWARES": {Middleware: NEAREST_TO_SPIDER},
            "RETRY_ENABLED": False,
        },
    )
    failed, fallback = result.requests("request_scheduled")

    assert responses == [None]
    assert fallback.parent_id == failed.id


def test_start_can_be_replaced_without_running_it(crawl: Crawl) -> None:
    started: list[bool] = []

    class Middleware:
        async def process_start(self, start: AsyncIterator[Any]) -> AsyncIterator[Any]:
            yield {"from": "middleware"}

    class Spider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            started.append(True)
            yield {"from": "spider"}

    result = crawl(Spider, {"SPIDER_MIDDLEWARES": {Middleware: NEAREST_TO_SPIDER}})

    assert result.items() == [{"from": "middleware"}]
    assert started == []


def test_only_an_engine_side_middleware_notices_removed_items(crawl: Crawl) -> None:
    seen: dict[str, list[Any]] = {"spider side": [], "engine side": []}

    class Observer:
        side: str

        async def process_spider_output(
            self, response: Response, result: AsyncIterator[Any]
        ) -> AsyncIterator[Any]:
            async for output in result:
                seen[self.side].append(output)
                yield output

    class SpiderSide(Observer):
        side = "spider side"

    class EngineSide(Observer):
        side = "engine side"

    class RemoveItems:
        async def process_spider_output(
            self, response: Response, result: AsyncIterator[Any]
        ) -> AsyncIterator[Any]:
            async for output in result:
                if output["keep"]:
                    yield output

    class Spider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"keep": False}
            yield {"keep": True}

    result = crawl(
        Spider,
        {
            "SPIDER_MIDDLEWARES": {
                SpiderSide: NEAREST_TO_SPIDER,
                RemoveItems: 500,
                EngineSide: NEAREST_TO_ENGINE,
            }
        },
    )

    assert seen["spider side"] == [{"keep": False}, {"keep": True}]
    assert seen["engine side"] == [{"keep": True}]
    assert result.items() == [{"keep": True}]
