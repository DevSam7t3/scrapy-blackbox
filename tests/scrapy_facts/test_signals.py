"""Which signals Scrapy sends, and when."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from scrapy import Request, signals
from scrapy.http import Response

from tests.conftest import Crawl
from tests.crawling import SiteSpider


def test_an_offsite_request_disappears_after_being_scheduled(crawl: Crawl) -> None:
    class Spider(SiteSpider):
        allowed_domains = ("127.0.0.1",)

        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/offsite", host="localhost"))

    result = crawl(Spider)

    assert len(result.requests("request_scheduled")) == 1
    assert result.requests("request_dropped") == []
    assert result.requests("request_reached_downloader") == []
    assert result.stats["offsite/filtered"] == 1


def test_a_duplicate_request_is_reported_as_dropped(crawl: Crawl) -> None:
    class Spider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"))
            yield Request(self.site.url("/product"))

    result = crawl(Spider)
    _, duplicate = result.requests("request_scheduled")

    assert result.requests("request_dropped") == [duplicate]


def test_item_signals_arrive_before_spider_closed(crawl: Crawl) -> None:
    class SlowPipeline:
        async def process_item(self, item: Any) -> Any:
            await asyncio.sleep(0.3)
            return item

    class Spider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"))
            yield {"from": "start"}

        def parse(self, response: Response) -> Any:
            yield {"from": "callback"}

    result = crawl(Spider, {"ITEM_PIPELINES": {SlowPipeline: 1}})

    assert {item["from"] for item in result.items()} == {"start", "callback"}
    assert result.names()[-1] == "spider_closed"


def test_a_retried_response_does_not_send_response_received(crawl: Crawl) -> None:
    class Spider(SiteSpider):
        start_path = "/flaky"

    result = crawl(Spider)
    responses = [e["response"] for n, e in result.events if n == "response_received"]

    assert len(result.requests("request_left_downloader")) == 2
    assert [response.status for response in responses] == [200]


def test_the_downloader_knows_which_requests_were_not_scheduled(crawl: Crawl) -> None:
    unscheduled: dict[str, bool] = {}

    class Spider(SiteSpider):
        async def parse(self, response: Response) -> None:
            await Request(self.site.url("/inline"))

    class Middleware:
        def __init__(self, crawler: Any) -> None:
            self.crawler = crawler

        @classmethod
        def from_crawler(cls, crawler: Any) -> Any:
            return cls(crawler)

        def process_request(self, request: Request) -> None:
            # This is private in Scrapy, and nothing public tells the same.
            requests = self.crawler.engine.downloader.middleware._unscheduled_requests
            unscheduled[request.url.rpartition("/")[2]] = request in requests

    crawl(Spider, {"DOWNLOADER_MIDDLEWARES": {Middleware: 1}})

    assert unscheduled == {"product": False, "inline": True}


def test_the_engine_passes_every_failure_through_one_method(crawl: Crawl) -> None:
    """Also an error of process_response, which no other component is told."""
    seen: list[str] = []

    class FailingMiddleware:
        def process_response(self, request: Request, response: Response) -> Response:
            raise ValueError

    class Extension:
        def __init__(self, crawler: Any) -> None:
            self.crawler = crawler
            crawler.signals.connect(self.spider_opened, signals.spider_opened)

        @classmethod
        def from_crawler(cls, crawler: Any) -> Any:
            return cls(crawler)

        def spider_opened(self) -> None:
            scraper = self.crawler.engine.scraper
            original = scraper.enqueue_scrape

            def enqueue_scrape(result: Any, request: Request) -> Any:
                seen.append(type(result.value).__name__)
                return original(result, request)

            scraper.enqueue_scrape = enqueue_scrape

    settings = {
        "EXTENSIONS": {Extension: 1},
        "DOWNLOADER_MIDDLEWARES": {FailingMiddleware: 500},
    }
    crawl(SiteSpider, settings)

    assert seen == ["ValueError"]
