"""The Scrapy components that turn a normal crawl into a replay."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Self

from scrapy import Request, Spider, signals
from scrapy.crawler import Crawler
from scrapy.exceptions import CloseSpider
from scrapy.http import Response
from scrapy.settings import BaseSettings, default_settings
from scrapy.utils.misc import load_object

from scrapy_blackbox.codec import Encoder, JsonObject, decode_fields
from scrapy_blackbox.error_text import error_message
from scrapy_blackbox.inputs import (
    BODY_LOSSES,
    DEFAULT_CALLBACK,
    loss_of_argument,
    name_of_callback,
)
from scrapy_blackbox.ordering import order_after_all, order_before_all
from scrapy_blackbox.pages import RecordedPage, describe_request
from scrapy_blackbox.redact import REDACTED
from scrapy_blackbox.replay.compare import (
    Comparison,
    Outcome,
    compare_items,
    compare_requests,
)
from scrapy_blackbox.replay.session import PageInReplay, Session, current_page
from scrapy_blackbox.replay.watch import (
    watch_request_headers,
    watch_response,
    watched_request,
)
from scrapy_blackbox.responses import build_error, build_response

logger = logging.getLogger(__name__)

# A spider can have this method to do what its start() does before the requests.
SETUP_METHOD = "blackbox_replay_setup"

# Whether the spider middlewares of the project take part.
SPIDER_MIDDLEWARES_SETTING = "BLACKBOX_REPLAY_SPIDER_MIDDLEWARES"

# lxml has its own class for text, which behaves like any other text. Every rule of
# a CrawlSpider saves such a text in meta.
HARMLESS_LOSS = "_ElementUnicodeResult saved as str"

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
            # The installed reactor runs the replay, whatever a spider prefers.
            "ASYNCIO_EVENT_LOOP": None,
            "TWISTED_REACTOR": default_settings.TWISTED_REACTOR,
            # It would hold page objects that were made from other pages.
            "SCRAPY_POET_CACHE": None,
        }
        for name in DEFAULTS_TO_RESTORE:
            overrides[name] = getattr(default_settings, name)
        settings.setdict(overrides, "cmdline")

        spider = "SPIDER_MIDDLEWARES"
        if not settings.getbool(SPIDER_MIDDLEWARES_SETTING, True):
            # Those of Scrapy are needed to run a callback at all.
            settings.set(spider, {}, "cmdline")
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
        page = self._session.take_page(request)
        if page is not None:
            # Scrapy can start a request while the callback of another page runs.
            current_page.set(None)
            response = build_response(page.page, request)
            return watch_response(response, "response", page.note_unsaved_value)
        waiting = current_page.get()
        if waiting is None:
            raise self._not_recorded(request, "is not in the recording")
        try:
            return self._answer(waiting, request)
        except NotRecordedError as error:
            waiting.problem = waiting.problem or str(error)
            raise

    def _answer(self, waiting: PageInReplay, request: Request) -> Response:
        """Answer an inline request as in the recording, also with its error."""
        fingerprint = None
        # The recorder does not need it either.
        with suppress(Exception):
            fingerprinter = self._crawler.request_fingerprinter
            fingerprint = fingerprinter.fingerprint(request).hex()
        url = self._session.redactor.url(request.url)
        answer = waiting.take_answer(request.method, url, fingerprint)
        if answer is None:
            raise self._not_recorded(request, "is not in the recording")
        if answer.problem is not None:
            raise self._not_recorded(request, answer.problem)
        if answer.response is None:
            raise build_error(answer)

        if answer.final_url is None:
            request.meta.update(answer.meta)
        else:
            # The response belongs to the request of the last redirect.
            meta = request.meta | answer.meta
            request = request.replace(url=answer.final_url, meta=meta)
        note = waiting.note_unsaved_value
        watch_request_headers(request, "the awaited response.request", note)
        try:
            response = build_response(answer.response, request)
        except Exception as error:
            raise self._not_recorded(request, f"is damaged: {error}") from error
        return watch_response(response, "the awaited response", note)

    def _not_recorded(self, request: Request, problem: str) -> NotRecordedError:
        # Others can log this error, so it must not hold a secret.
        return NotRecordedError(self._session.redactor.text(f"{request} {problem}"))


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
        for page in self._session.pages:
            try:
                if problem is not None:
                    raise LookupError(problem)
                request = self._build_request(page)
            except Exception as error:
                self._session.cannot_replay(page, str(error))
                continue
            self._session.add_request(request, page)
            yield request

    async def _set_up_spider(self) -> str | None:
        """Call the spider's own setup. Return what went wrong, if anything."""
        set_up = getattr(self._crawler.spider, SETUP_METHOD, None)
        if not callable(set_up):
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

    def _build_request(self, page_in_replay: PageInReplay) -> Request:
        page = page_in_replay.page
        if page.replay_problem is not None:
            raise LookupError(page.replay_problem)
        callback = getattr(self._crawler.spider, page.callback, None)
        if not callable(callback) or _is_method_of_scrapy(callback, page.callback):
            raise LookupError(f"the spider has no callback {page.callback!r}")
        return watched_request(
            "response.request",
            page_in_replay.note_unsaved_value,
            has_lost_body=not BODY_LOSSES.isdisjoint(page.losses),
            url=page.request_url or page.url,
            priority=page.priority,
            method=page.method,
            # As in the crawl, so that others can tell that parse() is meant.
            callback=None if page.callback == DEFAULT_CALLBACK else callback,
            errback=partial(self._page_failed, page_in_replay),
            cb_kwargs=decode_fields(page.cb_kwargs),
            # Repeated and offsite pages must reach their callback too.
            dont_filter=True,
            # The callback accepted this status when the page was recorded.
            meta=decode_fields(page.meta) | {"handle_httpstatus_all": True},
        )

    def _page_failed(self, page: PageInReplay, failure: Any) -> None:
        """Another component failed, so the callback never got the page."""
        self._session.cannot_replay(page, repr(failure.value))


def _is_method_of_scrapy(callback: Any, name: str) -> bool:
    """Whether a recording names a method that is not meant as a callback."""
    own = getattr(Spider, name, None)
    is_inherited = own is not None and getattr(callback, "__func__", callback) is own
    return is_inherited and name not in (DEFAULT_CALLBACK, "parse")


class CollectOutput:
    """Compares what each callback yields with the recording.

    Nothing is passed on: items need no pipeline, and requests are not followed.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._session = Session.of(crawler)
        # Recorded items lost their secrets, so replayed ones must lose them too.
        self._encoder = Encoder(self._session.redactor)
        self._outputs: dict[PageInReplay, _Output] = {}

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(crawler)

    def process_spider_input(self, response: Response) -> None:
        page = self._session.page_of(response)
        current_page.set(page)
        if page is None:
            return
        page.is_running = True
        if response.request is not None:
            # It was for errors before the callback. A callback cannot await a
            # request that has one.
            response.request.errback = None
        for loss in _losses_left(page.page, response):
            page.add_doubt(loss)

    async def process_spider_output(
        self, response: Response | None, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        page = self._session.page_of(response)
        output = _Output()
        if page is not None:
            # Needed as well if the callback raises an error later.
            self._outputs[page] = output
        async for element in result:
            # Convert each item at once, as the recorder does, because the
            # callback may change it later.
            if isinstance(element, Request):
                output.requests.append(self._describe_request(element))
            elif element is not None:
                output.items.append(self._encoder.item(element))
                output.classes.append(type(element).__name__)

        if page is not None:
            comparison = self._compare(page, output)
            has_error = page.page.error_type is not None
            if has_error and comparison.outcome is not Outcome.BROKEN:
                # It raised an error when it was recorded, and now it does not.
                comparison = replace(comparison, outcome=Outcome.FIXED)
            self._session.add_result(page, comparison, output.items)

        # An async generator needs a yield, even if it never runs.
        nothing: tuple[Any, ...] = ()
        for element in nothing:
            yield element

    def process_spider_exception(
        self, response: Response | None, exception: Exception
    ) -> tuple[()]:
        page = self._session.page_of(response)
        if page is not None:
            self._add_failure(page, exception)
        # Handled here, so that CloseSpider does not end the whole replay.
        return ()

    def _add_failure(self, page: PageInReplay, exception: Exception) -> None:
        recorded_type = page.page.error_type
        output = self._outputs.get(page, _Output())
        # CloseSpider is a normal way to stop, so it was not saved as an error.
        is_normal = isinstance(exception, CloseSpider) and not recorded_type
        has_same_type = type(exception).__name__ == recorded_type
        has_same_text = has_same_type and self._has_same_text(page.page, exception)
        attribute = _missing_attribute(exception, self._crawler.spider)
        if is_normal or has_same_text:
            comparison = self._compare(page, output)
        elif attribute is not None:
            page.problem = page.problem or (
                f"the spider has no attribute {attribute!r}. If start() sets it, set "
                f"it in {SETUP_METHOD}() too, because a replay does not run start()"
            )
            comparison = Comparison(Outcome.CANNOT_REPLAY)
        elif has_same_type:
            comparison = self._compare(page, output)
            if comparison.outcome is Outcome.SAME:
                comparison = Comparison(Outcome.CHANGED)
        else:
            comparison = Comparison(Outcome.BROKEN)
        self._session.add_result(page, comparison, output.items, repr(exception))

    def _has_same_text(self, page: RecordedPage, exception: Exception) -> bool:
        if page.error_text is None:
            return True
        text = error_message(exception, self._session.redactor)
        return _without_addresses(text) == _without_addresses(page.error_text)

    def _describe_request(self, request: Request) -> str:
        spider = self._crawler.spider
        assert spider is not None
        callback = name_of_callback(request, spider)
        url = self._session.redactor.url(request.url)
        return describe_request(request.method, url, callback)

    def _compare(self, page: PageInReplay, output: _Output) -> Comparison:
        recorded = self._encoder.clean(page.page.items)
        # Not every read is noticed, but its value can be.
        has_removed_value = _count_redacted(output.items) > _count_redacted(recorded)
        if has_removed_value and not page.doubts:
            page.add_doubt("an item has a value that was removed from the recording")
        comparison = compare_items(recorded, output.items, self._session.fields)
        has_other_classes = page.page.item_classes not in ([], output.classes)
        if self._session.fields.only is not None:
            return comparison
        if has_other_classes and comparison.outcome is Outcome.SAME:
            comparison = replace(comparison, outcome=Outcome.CHANGED)
        if page.page.n_requests is None:
            return comparison
        followed, n_followed = page.page.requests, page.page.n_requests
        return compare_requests(comparison, followed, n_followed, output.requests)


@dataclass(slots=True)
class _Output:
    """The items that a callback yielded so far."""

    items: list[JsonObject] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)


def _count_redacted(items: list[JsonObject]) -> int:
    return json.dumps(items).count(REDACTED)


def _without_addresses(text: str) -> str:
    """Remove the places in memory, which are different in every run."""
    return re.sub(r"0x[0-9a-fA-F]+", "0x", text)


def _losses_left(page: RecordedPage, response: Response) -> list[str]:
    """What the recording lost, without what is noticed or made again."""
    assert response.request is not None
    made_again = tuple(
        loss_of_argument(name, "")
        for name in response.request.cb_kwargs
        if name not in page.cb_kwargs
    )
    return [
        loss
        for loss in page.losses
        if loss not in BODY_LOSSES
        and not loss.startswith(made_again)
        and not loss.endswith(HARMLESS_LOSS)
    ]


def _missing_attribute(exception: Exception, spider: Spider | None) -> str | None:
    """The attribute that the spider itself does not have, if that is the error."""
    if isinstance(exception, AttributeError) and exception.obj is spider:
        return exception.name
    return None
