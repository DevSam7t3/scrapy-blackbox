"""Run Scrapy crawls inside the test process and record what they did."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable
from typing import Any, cast

from scrapy import Request, Spider, signals
from scrapy.crawler import AsyncCrawlerRunner
from scrapy.http import HtmlResponse, Response
from scrapy.settings import Settings

from tests.server import PRODUCT_PAGE, Site

CRAWL_TIMEOUT = 30

RECORDED_SIGNALS = (
    "request_scheduled",
    "request_dropped",
    "request_reached_downloader",
    "request_left_downloader",
    "response_received",
    "item_scraped",
    "item_dropped",
    "item_error",
    "spider_error",
    "spider_closed",
)


class SiteSpider(Spider):
    """Base spider for the tests. It requests one page of the local site."""

    name = "site"
    site: Site
    start_path = "/product"

    async def start(self) -> AsyncIterator[Any]:
        yield Request(self.site.url(self.start_path))


class CrawlResult:
    """The signals a finished crawl sent, in order, and its stats."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.stats: dict[str, Any] = {}

    def names(self) -> list[str]:
        return [name for name, _ in self.events]

    def requests(self, signal: str) -> list[Request]:
        return [event["request"] for name, event in self.events if name == signal]

    def items(self, signal: str = "item_scraped") -> list[Any]:
        return [event["item"] for name, event in self.events if name == signal]


class CrawlThread:
    """Keeps one Twisted reactor running, because a reactor cannot restart."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run_reactor, daemon=True)
        self._thread.start()
        self._ready.wait()

    def _run_reactor(self) -> None:
        from twisted.internet import asyncioreactor

        asyncio.set_event_loop(self._loop)
        asyncioreactor.install(self._loop)  # type: ignore[no-untyped-call]
        from twisted.internet import reactor

        self._reactor = cast(Any, reactor)
        self._reactor.callWhenRunning(self._ready.set)
        self._reactor.run(installSignalHandlers=False)

    def crawl(
        self,
        spider: type[Spider],
        settings: dict[str, Any] | None = None,
        **spider_args: Any,
    ) -> CrawlResult:
        future = asyncio.run_coroutine_threadsafe(
            _crawl(spider, settings or {}, spider_args), self._loop
        )
        return future.result(CRAWL_TIMEOUT)

    def stop(self) -> None:
        self._reactor.callFromThread(self._reactor.stop)
        self._thread.join()


async def _crawl(
    spider: type[Spider], settings: dict[str, Any], spider_args: dict[str, Any]
) -> CrawlResult:
    runner = AsyncCrawlerRunner(Settings({"TELNETCONSOLE_ENABLED": False, **settings}))
    crawler = runner.create_crawler(spider)
    result = CrawlResult()

    def record(name: str) -> Callable[..., None]:
        def receiver(**event: Any) -> None:
            result.events.append((name, event))

        return receiver

    for name in RECORDED_SIGNALS:
        # Signals hold weak references by default, which would lose the closure.
        crawler.signals.connect(record(name), getattr(signals, name), weak=False)
    await runner.crawl(crawler, **spider_args)
    result.stats = crawler.stats.get_stats()
    return result


def product_response(request: Request) -> Response:
    return HtmlResponse(
        request.url, body=PRODUCT_PAGE, encoding="utf-8", request=request
    )


def offline(serve: Callable[[Request], Response] = product_response) -> dict[str, Any]:
    """Settings that answer every HTTP request by calling ``serve``."""

    class OfflineHandler:
        lazy = False

        async def download_request(self, request: Request) -> Response:
            return serve(request)

        async def close(self) -> None:
            pass

    return {"DOWNLOAD_HANDLERS": {"http": OfflineHandler, "https": OfflineHandler}}
