"""Reruns callbacks on recorded pages, without using the network."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Self

from scrapy import Request, Spider, signals
from scrapy.crawler import AsyncCrawlerRunner, Crawler
from scrapy.exceptions import CloseSpider
from scrapy.http import Response
from scrapy.settings import BaseSettings, Settings, default_settings

from scrapy_blackbox.codec import Encoder, JsonObject, decode_fields
from scrapy_blackbox.compare import Comparison, Outcome, compare_items
from scrapy_blackbox.config import Config
from scrapy_blackbox.ordering import order_after_all, order_before_all
from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.responses import build_response
from scrapy_blackbox.store.reader import load_pages

SESSION_SETTING = "BLACKBOX_REPLAY_SESSION"

# Later than any other add-on, so that replay has the last word on settings.
ADDON_ORDER = 1_000_000

# Every scheme that Scrapy can download, also when it runs without a reactor.
URL_SCHEMES = ("data", "file", "ftp", "ftps", "http", "https", "s3")

# Projects often replace these with versions that use a shared server, such as
# Redis. A replay must not connect to it or take requests from it.
DEFAULTS_TO_RESTORE = (
    "DOWNLOADER",
    "DUPEFILTER_CLASS",
    "ITEM_PROCESSOR",
    "SCHEDULER",
    "SCHEDULER_DISK_QUEUE",
    "SCHEDULER_MEMORY_QUEUE",
    "SCHEDULER_PRIORITY_QUEUE",
    "STATS_CLASS",
)

# The number of the page whose callback is running.
_current_page: ContextVar[int | None] = ContextVar("blackbox_page", default=None)


class NotRecordedError(Exception):
    """The spider asked for a page that is not in the recording."""


@dataclass(frozen=True, slots=True)
class PageResult:
    """How the replay of one page compares with its recording."""

    page: RecordedPage
    comparison: Comparison
    items: list[JsonObject]
    error: str | None = None

    @property
    def outcome(self) -> Outcome:
        return self.comparison.outcome


async def replay(
    spider_class: type[Spider],
    recording: Path,
    settings: Settings | None = None,
    spider_args: Mapping[str, Any] | None = None,
) -> list[PageResult]:
    """Run the spider's current callbacks on every page of a recording.

    The recording chooses which methods of the spider are called, and with
    which arguments, so only replay recordings that you trust.
    """
    session = _Session(load_pages(recording))
    crawler = AsyncCrawlerRunner(settings).create_crawler(spider_class)
    overrides = {
        SESSION_SETTING: session,
        # Set before add-ons load, so that ours does not install the recorder.
        "BLACKBOX_ENABLED": False,
        "ADDONS": {**crawler.settings.getdict("ADDONS"), _ReplayAddon: ADDON_ORDER},
    }
    crawler.settings.setdict(overrides, "cmdline")
    await crawler.crawl_async(**(spider_args or {}))
    return session.finish()


@dataclass(slots=True)
class _Session:
    """The pages being replayed and the results so far."""

    pages: list[RecordedPage]
    results: dict[int, PageResult] = field(default_factory=dict)
    # Requests are recognised by id, because spiders can copy everything else.
    page_numbers: dict[int, int] = field(default_factory=dict)
    # Why a page cannot be replayed, even if its callback hides the error.
    missing: dict[int, str] = field(default_factory=dict)

    @classmethod
    def of(cls, crawler: Crawler) -> _Session:
        session: _Session = crawler.settings[SESSION_SETTING]
        return session

    def number_of(self, response: Response | None) -> int | None:
        if response is None or response.request is None:
            return None
        return self.page_numbers.get(response.request.id)

    def add_result(
        self,
        number: int,
        comparison: Comparison,
        items: list[JsonObject] | None = None,
        error: str | None = None,
    ) -> None:
        if number in self.results:
            # The callback failed, but another middleware recovered from it.
            return
        page = self.pages[number]
        if number in self.missing:
            comparison = Comparison(Outcome.CANNOT_REPLAY)
            error = self.missing[number]
        elif page.losses and comparison.outcome is not Outcome.SAME:
            comparison = replace(comparison, outcome=Outcome.UNCERTAIN)
        self.results[number] = PageResult(page, comparison, items or [], error)

    def cannot_replay(self, number: int, reason: str) -> None:
        self.missing.setdefault(number, reason)
        self.add_result(number, Comparison(Outcome.CANNOT_REPLAY))

    def finish(self) -> list[PageResult]:
        for number in range(len(self.pages)):
            if number not in self.results:
                self.cannot_replay(
                    number, "the callback did not finish, or the spider closed early"
                )
        return [self.results[number] for number in range(len(self.pages))]


class _ReplayAddon:
    """Turns a normal crawl into an offline one."""

    def update_settings(self, settings: BaseSettings) -> None:
        overrides: dict[str, Any] = {
            "BLACKBOX_REPLAY": True,
            "DOWNLOAD_DELAY": 0,
            "DOWNLOAD_HANDLERS": dict.fromkeys(URL_SCHEMES, _RefusingHandler),
            "DOWNLOAD_HANDLERS_BASE": {},
            "DOWNLOAD_HANDLERS_BY_NAME": {},
            "DOWNLOAD_SLOTS": {},
            "DOWNLOADER_MIDDLEWARES": {_ServeRecordedPages: 0},
            "DOWNLOADER_MIDDLEWARES_BASE": {},
            "EXTENSIONS": {},
            "EXTENSIONS_BASE": {},
            "ITEM_PIPELINES": {},
            "JOBDIR": None,
        }
        for name in DEFAULTS_TO_RESTORE:
            overrides[name] = getattr(default_settings, name)
        settings.setdict(overrides, "cmdline")

        middlewares = "SPIDER_MIDDLEWARES"
        settings.set_in_component_priority_dict(
            middlewares, _InjectRecordedPages, order_before_all(settings, middlewares)
        )
        settings.set_in_component_priority_dict(
            middlewares, _CollectOutput, order_after_all(settings, middlewares)
        )


class _RefusingHandler:
    """Makes sure that no request can leave through Scrapy."""

    lazy = True

    async def download_request(self, request: Request) -> Response:
        raise NotRecordedError(f"{request} is not in the recording")

    async def close(self) -> None:
        pass


class _ServeRecordedPages:
    """Answers requests before they reach the downloader.

    Unlike a download handler, a downloader middleware always knows which page
    awaited an inline request.
    """

    def __init__(self, session: _Session) -> None:
        self._session = session

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(_Session.of(crawler))

    def process_request(self, request: Request) -> Response:
        number = self._session.page_numbers.get(request.id)
        if number is not None:
            return build_response(self._session.pages[number], request)
        error = NotRecordedError(f"{request} is not in the recording")
        waiting_page = _current_page.get()
        if waiting_page is not None:
            self._session.missing.setdefault(waiting_page, repr(error))
        raise error


class _InjectRecordedPages:
    """Requests the recorded pages in place of the spider's start().

    It is the spider middleware nearest to the engine, so no other middleware
    can filter or replace these requests.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._session = _Session.of(crawler)
        self._closing: asyncio.Future[None] | None = None

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        middleware = cls(crawler)
        crawler.signals.connect(middleware.spider_idle, signals.spider_idle)
        return middleware

    async def process_start(self, start: AsyncIterator[Any]) -> AsyncIterator[Any]:
        for number, page in enumerate(self._session.pages):
            try:
                request = self._build_request(page)
            except Exception as error:
                self._session.cannot_replay(number, str(error))
                continue
            self._session.page_numbers[request.id] = number
            yield request

    def spider_idle(self) -> None:
        """Close the spider, even if it wants to wait for more work."""
        if self._closing is None:
            close = self._crawler.engine.close_spider_async(reason="finished")
            self._closing = asyncio.ensure_future(close)

    def _build_request(self, page: RecordedPage) -> Request:
        if page.replay_problem is not None:
            raise LookupError(page.replay_problem)
        callback = getattr(self._crawler.spider, page.callback, None)
        if not callable(callback):
            raise LookupError(f"the spider has no method {page.callback!r}")
        return Request(
            page.url,
            callback=callback,
            cb_kwargs=decode_fields(page.cb_kwargs),
            # Repeated and offsite pages must reach their callback too.
            dont_filter=True,
            # The callback accepted this status when the page was recorded.
            meta=decode_fields(page.meta) | {"handle_httpstatus_all": True},
        )


class _CollectOutput:
    """Compares what each callback yields with the recording.

    Nothing is passed on: items need no pipeline, and requests are not followed.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._session = _Session.of(crawler)
        # Recorded items lost their secrets, so replayed ones must lose them too.
        self._encoder = Encoder(Config.from_settings(crawler.settings).redactor())
        self._items: dict[int, list[JsonObject]] = {}

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(crawler)

    def process_spider_input(self, response: Response) -> None:
        _current_page.set(self._session.number_of(response))

    async def process_spider_output(
        self, response: Response | None, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        number = self._session.number_of(response)
        items: list[JsonObject] = []
        if number is not None:
            # Needed as well if the callback raises an error later.
            self._items[number] = items
        async for output in result:
            # Convert each item at once, as the recorder does, because the
            # callback may change it later.
            if output is not None and not isinstance(output, Request):
                items.append(self._encoder.item(output))

        if number is not None:
            page = self._session.pages[number]
            comparison = compare_items(self._encoder.clean(page.items), items)
            if page.error_type and comparison.outcome is not Outcome.BROKEN:
                # It raised an error when it was recorded, and now it does not.
                comparison = replace(comparison, outcome=Outcome.FIXED)
            self._session.add_result(number, comparison, items)

        # An async generator needs a yield, even if it never runs.
        nothing: tuple[Any, ...] = ()
        for output in nothing:
            yield output

    def process_spider_exception(
        self, response: Response | None, exception: Exception
    ) -> tuple[()]:
        number = self._session.number_of(response)
        if number is not None:
            page = self._session.pages[number]
            items = self._items.get(number, [])
            comparison = Comparison(Outcome.BROKEN)
            # CloseSpider is a normal way to stop, so it was not saved as an error.
            is_normal = isinstance(exception, CloseSpider) and not page.error_type
            if is_normal or type(exception).__name__ == page.error_type:
                comparison = compare_items(self._encoder.clean(page.items), items)
            self._session.add_result(number, comparison, items, repr(exception))
        # Handled here, so that CloseSpider does not end the whole replay.
        return ()
