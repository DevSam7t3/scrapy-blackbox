"""The Scrapy components that turn a normal crawl into a replay."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import replace
from functools import partial
from typing import Any, Self

from scrapy import Request, Spider, signals
from scrapy.crawler import Crawler
from scrapy.exceptions import CloseSpider
from scrapy.http import Response
from scrapy.settings import BaseSettings, default_settings
from scrapy.utils.misc import load_object

from scrapy_blackbox.codec import Encoder, JsonObject, decode_fields
from scrapy_blackbox.inputs import DEFAULT_CALLBACK
from scrapy_blackbox.ordering import order_after_all, order_before_all
from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.replay.compare import Comparison, Outcome, compare_items
from scrapy_blackbox.replay.headers import (
    watch_request_headers,
    watch_response_headers,
)
from scrapy_blackbox.replay.session import Session, current_page
from scrapy_blackbox.responses import build_error, build_response

logger = logging.getLogger(__name__)

# A spider can have this method to do what its start() does before the requests.
SETUP_METHOD = "blackbox_replay_setup"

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


class NotRecordedError(Exception):
    """The spider asked for a page that is not in the recording."""


class OfflineAddon:
    """Replaces everything that could use the network or save something."""

    def update_settings(self, settings: BaseSettings) -> None:
        middlewares = {ServeRecordedPages: 0} | _page_object_middlewares(settings)
        overrides: dict[str, Any] = {
            "BLACKBOX_REPLAY": True,
            "DOWNLOAD_DELAY": 0,
            "DOWNLOAD_HANDLERS": dict.fromkeys(URL_SCHEMES, RefusingHandler),
            "DOWNLOAD_HANDLERS_BASE": {},
            "DOWNLOAD_HANDLERS_BY_NAME": {},
            "DOWNLOAD_SLOTS": {},
            "DOWNLOADER_MIDDLEWARES": middlewares,
            "DOWNLOADER_MIDDLEWARES_BASE": {},
            "EXTENSIONS": {},
            "EXTENSIONS_BASE": {},
            "ITEM_PIPELINES": {},
            "JOBDIR": None,
            # It would hold page objects that were made from other pages.
            "SCRAPY_POET_CACHE": None,
        }
        for name in DEFAULTS_TO_RESTORE:
            overrides[name] = getattr(default_settings, name)
        settings.setdict(overrides, "cmdline")

        spider = "SPIDER_MIDDLEWARES"
        settings.set_in_component_priority_dict(
            spider, InjectRecordedPages, order_before_all(settings, spider)
        )
        settings.set_in_component_priority_dict(
            spider, CollectOutput, order_after_all(settings, spider)
        )


def _page_object_middlewares(settings: BaseSettings) -> dict[Any, int]:
    """The middleware of scrapy-poet, which gives callbacks their page objects."""
    configured = settings.get_component_priority_dict_with_base(
        "DOWNLOADER_MIDDLEWARES"
    )
    found: dict[Any, int] = {}
    for component, order in configured.items():
        # The class of another middleware is not needed, so it may be missing.
        with suppress(Exception):
            ancestors = inspect.getmro(load_object(component))
            if order is not None and any(map(_is_page_object_middleware, ancestors)):
                # After ours, which has the first word on every request.
                found[component] = max(1, int(order))
    return found


def _is_page_object_middleware(cls: type) -> bool:
    is_from_scrapy_poet = cls.__module__.partition(".")[0] == "scrapy_poet"
    return is_from_scrapy_poet and cls.__name__ == "InjectionMiddleware"


class RefusingHandler:
    """Makes sure that no request can leave through Scrapy."""

    lazy = True

    async def download_request(self, request: Request) -> Response:
        raise NotRecordedError(f"{request} is not in the recording")

    async def close(self) -> None:
        pass


class ServeRecordedPages:
    """Answers requests before they reach the downloader.

    Unlike a download handler, a downloader middleware always knows which page
    awaited an inline request.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._session = Session.of(crawler)

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(crawler)

    def process_request(self, request: Request) -> Response:
        number = self._session.take_page(request)
        if number is not None:
            # Scrapy can start a request while the callback of another page runs.
            current_page.set(None)
            page = self._session.pages[number]
            request.headers = watch_request_headers(
                partial(_note_hidden, self._session, number, "request header")
            )
            return self._watch(build_response(page, request), number)
        waiting = current_page.get()
        if waiting is None:
            raise NotRecordedError(f"{request} is not in the recording")
        return self._answer(waiting, request)

    def _answer(self, waiting: int, request: Request) -> Response:
        """Answer an inline request as in the recording, also with its error."""
        fingerprint = self._crawler.request_fingerprinter.fingerprint(request).hex()
        answer = self._session.take_answer(waiting, request, fingerprint)
        if answer is None:
            problem: str | None = "is not in the recording"
        else:
            problem = answer.problem
        if answer is None or problem is not None:
            error = NotRecordedError(f"{request} {problem}")
            self._session.mark_missing(waiting, str(error))
            raise error
        if answer.response is None:
            raise build_error(answer)
        return self._watch(build_response(answer.response, request), waiting)

    def _watch(self, response: Response, number: int) -> Response:
        note = partial(_note_hidden, self._session, number, "response header")
        response.headers = watch_response_headers(response.headers, note)
        return response


def _note_hidden(session: Session, number: int, kind: str, name: str) -> None:
    """Remember that a callback read a value that the recording does not have."""
    # Other components read headers as well, before the callback runs.
    if current_page.get() == number:
        session.add_doubt(number, f"it read the {kind} {name!r}, which is not saved")


class InjectRecordedPages:
    """Requests the recorded pages in place of the spider's start().

    It is the spider middleware nearest to the engine, so no other middleware
    can filter or replace these requests.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._session = Session.of(crawler)
        self._closing: asyncio.Future[None] | None = None

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        middleware = cls(crawler)
        crawler.signals.connect(middleware.spider_idle, signals.spider_idle)
        return middleware

    async def process_start(self, start: AsyncIterator[Any]) -> AsyncIterator[Any]:
        problem = await self._set_up_spider()
        for number, page in enumerate(self._session.pages):
            try:
                if problem is not None:
                    raise LookupError(problem)
                request = self._build_request(number, page)
            except Exception as error:
                self._session.cannot_replay(number, str(error))
                continue
            self._session.add_request(request, number)
            yield request

    async def _set_up_spider(self) -> str | None:
        """Call the spider's own setup. Return what went wrong, if anything."""
        set_up = getattr(self._crawler.spider, SETUP_METHOD, None)
        if set_up is None:
            return None
        try:
            result = set_up()
            if inspect.isawaitable(result):
                await result
        except Exception as error:
            logger.exception("%s() failed, so no page can be replayed.", SETUP_METHOD)
            return f"{SETUP_METHOD}() raised {error!r}"
        return None

    def spider_idle(self) -> None:
        """Close the spider, even if it wants to wait for more work."""
        if self._closing is None:
            close = self._crawler.engine.close_spider_async(reason="finished")
            self._closing = asyncio.ensure_future(close)

    def _build_request(self, number: int, page: RecordedPage) -> Request:
        if page.replay_problem is not None:
            raise LookupError(page.replay_problem)
        callback = getattr(self._crawler.spider, page.callback, None)
        if not callable(callback):
            raise LookupError(f"the spider has no method {page.callback!r}")
        return Request(
            page.url,
            method=page.method,
            # As in the crawl, so that others can tell that parse() is meant.
            callback=None if page.callback == DEFAULT_CALLBACK else callback,
            errback=partial(self._page_failed, number),
            cb_kwargs=decode_fields(page.cb_kwargs),
            # Repeated and offsite pages must reach their callback too.
            dont_filter=True,
            # The callback accepted this status when the page was recorded.
            meta=decode_fields(page.meta) | {"handle_httpstatus_all": True},
        )

    def _page_failed(self, number: int, failure: Any) -> None:
        """Another component failed, so the callback never got the page."""
        self._session.cannot_replay(number, repr(failure.value))


class CollectOutput:
    """Compares what each callback yields with the recording.

    Nothing is passed on: items need no pipeline, and requests are not followed.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._session = Session.of(crawler)
        # Recorded items lost their secrets, so replayed ones must lose them too.
        self._encoder = Encoder(self._session.redactor)
        self._items: dict[int, list[JsonObject]] = {}

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(crawler)

    def process_spider_input(self, response: Response) -> None:
        number = self._session.number_of(response)
        current_page.set(number)
        if number is None:
            return
        self._session.start(number)
        for loss in _losses_left(self._session.pages[number], response):
            self._session.add_doubt(number, loss)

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
            comparison = self._compare(number, items)
            has_error = self._session.pages[number].error_type is not None
            if has_error and comparison.outcome is not Outcome.BROKEN:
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
            self._add_failure(number, exception)
        # Handled here, so that CloseSpider does not end the whole replay.
        return ()

    def _add_failure(self, number: int, exception: Exception) -> None:
        recorded_error = self._session.pages[number].error_type
        items = self._items.get(number, [])
        comparison = Comparison(Outcome.BROKEN)
        # CloseSpider is a normal way to stop, so it was not saved as an error.
        is_normal = isinstance(exception, CloseSpider) and not recorded_error
        if is_normal or type(exception).__name__ == recorded_error:
            comparison = self._compare(number, items)
        elif attribute := _missing_attribute(exception, self._crawler.spider):
            self._session.mark_missing(
                number,
                f"the spider has no attribute {attribute!r}. start() does not run "
                f"in a replay, so set what it sets in {SETUP_METHOD}() too",
            )
        self._session.add_result(number, comparison, items, repr(exception))

    def _compare(self, number: int, items: list[JsonObject]) -> Comparison:
        recorded = self._encoder.clean(self._session.pages[number].items)
        return compare_items(recorded, items, self._session.ignored_fields)


def _losses_left(page: RecordedPage, response: Response) -> list[str]:
    """What the recording lost, without the page objects that are made again."""
    assert response.request is not None
    made_again = tuple(
        f"cb_kwargs[{name!r}]: "
        for name in response.request.cb_kwargs
        if name not in page.cb_kwargs
    )
    return [loss for loss in page.losses if not loss.startswith(made_again)]


def _missing_attribute(exception: Exception, spider: Spider | None) -> str | None:
    """The attribute that the spider itself does not have, if that is the error."""
    if isinstance(exception, AttributeError) and exception.obj is spider:
        return exception.name
    return None
