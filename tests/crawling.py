"""Run Scrapy crawls inside the test process and record what they did."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from concurrent.futures import Future
from typing import Any, TypeVar, cast

from scrapy import Request, Spider, signals
from scrapy.crawler import AsyncCrawlerRunner
from scrapy.http import HtmlResponse, Response
from scrapy.settings import Settings

from tests.server import PRODUCT_PAGE, Site

T = TypeVar("T")

START_TIMEOUT = 10
CRAWL_TIMEOUT = 30
STOP_TIMEOUT = 10

BASE_SETTINGS = {
    "TELNETCONSOLE_ENABLED": False,
    # A proxy set on the developer's computer must not affect local requests.
    "HTTPPROXY_ENABLED": False,
}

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
        self._started: Future[None] = Future()
        self._thread = threading.Thread(target=self._run_reactor, daemon=True)
        self._thread.start()
        self._started.result(START_TIMEOUT)

    def _run_reactor(self) -> None:
        try:
            from twisted.internet import asyncioreactor

            asyncio.set_event_loop(self._loop)
            asyncioreactor.install(self._loop)  # type: ignore[no-untyped-call]
            from twisted.internet import reactor

            self._reactor = cast(Any, reactor)
            self._reactor.callWhenRunning(self._started.set_result, None)
            self._reactor.run(installSignalHandlers=False)
        except BaseException as error:
            if not self._started.done():
                self._started.set_exception(error)
            raise

    def run(self, coroutine: Coroutine[Any, Any, T]) -> T:
        """Run a coroutine in the reactor's event loop and wait for it."""
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        return future.result(CRAWL_TIMEOUT + STOP_TIMEOUT)

    def crawl(
        self,
        spider: type[Spider],
        settings: Mapping[str, Any] | None = None,
        **spider_args: Any,
    ) -> CrawlResult:
        return self.run(run_crawl(spider, settings or {}, spider_args))

    def stop(self) -> None:
        self._reactor.callFromThread(self._reactor.stop)
        self._thread.join(STOP_TIMEOUT)


async def run_crawl(
    spider: type[Spider], settings: Mapping[str, Any], spider_args: dict[str, Any]
) -> CrawlResult:
    all_settings = Settings(BASE_SETTINGS)
    # Keeps the priority of each value, if these are Settings.
    all_settings.update(settings)
    runner = AsyncCrawlerRunner(all_settings)
    crawler = runner.create_crawler(spider)
    result = CrawlResult()

    def record(name: str) -> Callable[..., None]:
        def receiver(**event: Any) -> None:
            result.events.append((name, event))

        return receiver

    for name in RECORDED_SIGNALS:
        # Signals hold weak references by default, which would lose the closure.
        crawler.signals.connect(record(name), getattr(signals, name), weak=False)

    task = asyncio.ensure_future(runner.crawl(crawler, **spider_args))
    _, unfinished = await asyncio.wait([task], timeout=CRAWL_TIMEOUT)
    if unfinished:
        # Stop the spider, so that it cannot disturb the next test.
        await asyncio.wait_for(crawler.stop_async(), STOP_TIMEOUT)
        raise TimeoutError(f"The crawl took longer than {CRAWL_TIMEOUT} seconds")
    await task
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
