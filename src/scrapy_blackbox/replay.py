"""Reruns callbacks on recorded pages, without using the network."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from scrapy import Request, Spider
from scrapy.crawler import AsyncCrawlerRunner, Crawler
from scrapy.http import Response, TextResponse
from scrapy.responsetypes import responsetypes
from scrapy.settings import BaseSettings, Settings

from scrapy_blackbox.compare import Comparison, Outcome, compare_items
from scrapy_blackbox.pages import JsonObject, RecordedPage, item_to_json
from scrapy_blackbox.store import load_pages

SESSION_SETTING = "BLACKBOX_REPLAY_SESSION"

# Later than any other add-on, so that nothing can change replay's settings.
ADDON_ORDER = 1_000_000

# Same position as the recorder, so both see the same items.
MIDDLEWARE_ORDER = 1100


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
    """Run the spider's current callbacks on every page of a recording."""
    session = _Session(load_pages(recording))
    crawler = AsyncCrawlerRunner(settings).create_crawler(spider_class)
    crawler.settings.set(SESSION_SETTING, session, "cmdline")
    crawler.settings.set(
        "ADDONS",
        {**crawler.settings.getdict("ADDONS"), _ReplayAddon: ADDON_ORDER},
        "cmdline",
    )
    await crawler.crawl_async(**(spider_args or {}))
    return session.finish()


@dataclass(slots=True)
class _Session:
    """The pages being replayed and the results so far."""

    pages: list[RecordedPage]
    results: dict[int, PageResult] = field(default_factory=dict)
    # Requests are recognised by id, because spiders can copy everything else.
    page_numbers: dict[int, int] = field(default_factory=dict)

    @classmethod
    def of(cls, crawler: Crawler) -> _Session:
        session: _Session = crawler.settings[SESSION_SETTING]
        return session

    def page_for(self, request: Request) -> RecordedPage:
        try:
            return self.pages[self.page_numbers[request.id]]
        except KeyError:
            raise NotRecordedError(f"{request} is not in the recording") from None

    def number_of(self, response: Response | None) -> int | None:
        if response is None or response.request is None:
            return None
        return self.page_numbers.get(response.request.id)

    def compare(self, number: int, items: list[JsonObject]) -> None:
        page = self.pages[number]
        # Keep an earlier result: the callback failed, but another middleware
        # recovered from it.
        self.results.setdefault(
            number, PageResult(page, compare_items(page.items, items), items)
        )

    def fail(self, number: int, outcome: Outcome, error: str) -> None:
        self.results[number] = PageResult(
            self.pages[number], Comparison(outcome), [], error
        )

    def finish(self) -> list[PageResult]:
        for number in range(len(self.pages)):
            if number not in self.results:
                self.fail(
                    number, Outcome.CANNOT_REPLAY, "the page never reached its callback"
                )
        return [self.results[number] for number in range(len(self.pages))]


class _ReplayAddon:
    """Turns a normal crawl into an offline one."""

    def update_settings(self, settings: BaseSettings) -> None:
        overrides: dict[str, Any] = {
            "BLACKBOX_ENABLED": False,
            "BLACKBOX_REPLAY": True,
            "DOWNLOAD_DELAY": 0,
            "DOWNLOAD_HANDLERS": {
                "http": _RecordingHandler,
                "https": _RecordingHandler,
            },
            "DOWNLOAD_HANDLERS_BASE": {},
            "DOWNLOAD_HANDLERS_BY_NAME": {},
            "DOWNLOADER_MIDDLEWARES": {},
            "DOWNLOADER_MIDDLEWARES_BASE": {},
            "EXTENSIONS": {},
            "EXTENSIONS_BASE": {},
            "ITEM_PIPELINES": {},
            "JOBDIR": None,
        }
        for name, value in overrides.items():
            settings.set(name, value, "cmdline")
        settings.set_in_component_priority_dict(
            "SPIDER_MIDDLEWARES", _ReplayMiddleware, MIDDLEWARE_ORDER
        )


class _RecordingHandler:
    """Answers requests from the recording instead of the network."""

    lazy = False

    def __init__(self, session: _Session) -> None:
        self._session = session

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(_Session.of(crawler))

    async def download_request(self, request: Request) -> Response:
        return _build_response(self._session.page_for(request), request)

    async def close(self) -> None:
        pass


class _ReplayMiddleware:
    """Feeds recorded pages to the spider and collects what it yields."""

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._session = _Session.of(crawler)

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(crawler)

    async def process_start(self, start: AsyncIterator[Any]) -> AsyncIterator[Any]:
        """Replace the spider's start(), which never runs."""
        for number, page in enumerate(self._session.pages):
            callback = getattr(self._crawler.spider, page.callback, None)
            if callback is None:
                self._session.fail(
                    number,
                    Outcome.CANNOT_REPLAY,
                    f"the spider has no method {page.callback!r}",
                )
                continue
            request = Request(
                page.url,
                callback=callback,
                cb_kwargs=page.cb_kwargs,
                dont_filter=True,
                # The recorded callback accepted this status.
                meta={"handle_httpstatus_all": True},
            )
            self._session.page_numbers[request.id] = number
            yield request

    async def process_spider_output(
        self, response: Response | None, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        items = [
            item_to_json(output)
            async for output in result
            if not isinstance(output, Request)
        ]
        number = self._session.number_of(response)
        if number is not None:
            self._session.compare(number, items)
        # Nothing is passed on: items need no pipeline, and new requests are not
        # followed. The empty loop makes this an async generator.
        nothing: tuple[Any, ...] = ()
        for output in nothing:
            yield output

    def process_spider_exception(
        self, response: Response | None, exception: Exception
    ) -> None:
        number = self._session.number_of(response)
        if number is None:
            return
        is_missing_page = isinstance(exception, NotRecordedError)
        self._session.fail(
            number,
            Outcome.CANNOT_REPLAY if is_missing_page else Outcome.BROKEN,
            repr(exception),
        )


def _build_response(page: RecordedPage, request: Request) -> Response:
    headers = {"Content-Type": page.content_type} if page.content_type else {}
    response_class = responsetypes.from_args(
        headers={name.encode(): value.encode() for name, value in headers.items()},
        url=page.url,
        body=page.body,
    )
    options: dict[str, Any] = {}
    if issubclass(response_class, TextResponse) and page.encoding:
        options["encoding"] = page.encoding
    return response_class(
        page.url,
        status=page.status,
        headers=headers,
        body=page.body,
        request=request,
        **options,
    )
