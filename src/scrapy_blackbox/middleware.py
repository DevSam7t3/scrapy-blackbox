"""Records what goes into and comes out of each callback."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self
from uuid import uuid4
from weakref import WeakKeyDictionary

from scrapy import Request, Spider, signals
from scrapy.crawler import Crawler
from scrapy.http import Response
from scrapy.utils.project import data_path

from scrapy_blackbox.pages import (
    JsonObject,
    RecordedPage,
    arguments_to_json,
    item_to_json,
)
from scrapy_blackbox.responses import content_type, encoding, response_class_name
from scrapy_blackbox.store import PageWriter

logger = logging.getLogger(__name__)

# Meta keys that Scrapy sets, or that only affect the download. A callback rarely
# depends on them, so a page that has only these can be replayed with confidence.
# Scrapy's other internal keys start with an underscore.
DOWNLOAD_META_KEYS = frozenset(
    {
        "allow_offsite",
        "bindaddress",
        "cookiejar",
        "delayed",
        "depth",
        "dont_cache",
        "dont_merge_cookies",
        "dont_obey_robotstxt",
        "dont_redirect",
        "dont_retry",
        "download_handler",
        "download_latency",
        "download_slot",
        "download_timeout",
        "handle_httpstatus_all",
        "handle_httpstatus_list",
        "is_start_request",
        "max_retry_times",
        "proxy",
        "redirect_reasons",
        "redirect_times",
        "redirect_ttl",
        "redirect_urls",
        "retry_times",
        "skip_dupefilter_once",
    }
)


@dataclass(frozen=True, slots=True)
class _CallbackInput:
    """What a callback received, copied before it could change anything."""

    callback: str
    cb_kwargs: JsonObject
    unsaved_meta: list[str]


class RecorderSpiderMiddleware:
    """Saves each page whose callback finished, with the items it yielded.

    An error in here is logged and counted, and never reaches the crawl.

    Request headers, cookies and the values in ``meta`` are not saved, because
    they often hold secrets and nothing removes those yet. URLs, callback
    arguments, items and page bodies are saved as they are.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._writer: PageWriter | None = None
        self._inputs: WeakKeyDictionary[Response, _CallbackInput] = WeakKeyDictionary()
        self._unfinished_pages = 0

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        middleware = cls(crawler)
        crawler.signals.connect(middleware.spider_opened, signals.spider_opened)
        crawler.signals.connect(middleware.spider_closed, signals.spider_closed)
        return middleware

    def spider_opened(self, spider: Spider) -> None:
        folder = Path(data_path(self._crawler.settings.get("BLACKBOX_DIR", "blackbox")))
        started_at = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        path = folder / spider.name / f"{started_at}-{uuid4().hex[:6]}.db"
        try:
            self._writer = PageWriter(path)
        except Exception:
            logger.exception("Cannot create the recording %s. Recording is off.", path)

    def spider_closed(self) -> None:
        if self._writer:
            self._writer.close()
            self._writer = None
        if self._unfinished_pages:
            # Another middleware failed, or stopped reading the output early.
            logger.warning(
                "%d pages were not recorded, because the output of their callback "
                "was not read to the end",
                self._unfinished_pages,
            )
            self._count("pages_skipped", self._unfinished_pages)

    def process_spider_input(self, response: Response) -> None:
        if self._writer is None:
            self._count("pages_skipped")
            return
        try:
            self._inputs[response] = self._describe_input(response)
        except Exception as error:
            self._skip(response, error)
        else:
            self._unfinished_pages += 1

    async def process_spider_output(
        self, response: Response | None, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        items: list[JsonObject] = []
        problem: Exception | None = None
        async for output in result:
            # Scrapy allows callbacks to yield None, and ignores it.
            is_item = output is not None and not isinstance(output, Request)
            if is_item and problem is None:
                try:
                    items.append(item_to_json(output))
                except Exception as error:
                    problem = error
            yield output

        # An errback has no response, or one that never reached a callback.
        callback_input = self._finish(response)
        if response is None or callback_input is None:
            return
        try:
            if problem is not None:
                raise problem
            self._save(response, callback_input, items)
        except Exception as error:
            self._skip(response, error)
        else:
            self._count("pages_recorded")

    def process_spider_exception(
        self, response: Response | None, exception: Exception
    ) -> None:
        if response is not None and self._finish(response) is not None:
            self._skip(response, exception)

    def _describe_input(self, response: Response) -> _CallbackInput:
        request = response.request
        assert request is not None
        return _CallbackInput(
            callback=self._callback_name(request),
            cb_kwargs=arguments_to_json(request.cb_kwargs),
            unsaved_meta=_spider_meta_keys(request),
        )

    def _callback_name(self, request: Request) -> str:
        """The name that replay can use to find the callback again."""
        if request.callback is None:
            # Scrapy calls this method, which calls parse() unless a class such
            # as CrawlSpider overrides it.
            return "_parse"
        name: str = getattr(request.callback, "__name__", "")
        if getattr(self._crawler.spider, name, None) != request.callback:
            raise ValueError("the callback is not a method of the spider")
        return name

    def _finish(self, response: Response | None) -> _CallbackInput | None:
        if response is None:
            return None
        callback_input = self._inputs.pop(response, None)
        if callback_input is not None:
            self._unfinished_pages -= 1
        return callback_input

    def _save(
        self,
        response: Response,
        callback_input: _CallbackInput,
        items: list[JsonObject],
    ) -> None:
        if self._writer is None:
            raise RuntimeError("the recording is already closed")
        self._writer.add(
            RecordedPage(
                url=response.url,
                status=response.status,
                response_class=response_class_name(response),
                content_type=content_type(response),
                encoding=encoding(response),
                body=response.body,
                callback=callback_input.callback,
                cb_kwargs=callback_input.cb_kwargs,
                items=items,
                unsaved_meta=callback_input.unsaved_meta,
            )
        )

    def _skip(self, response: Response, reason: Exception) -> None:
        logger.warning("Not recording %s: %r", response, reason)
        self._count("pages_skipped")

    def _count(self, name: str, count: int = 1) -> None:
        self._crawler.stats.inc_value(f"blackbox/{name}", count)


def _spider_meta_keys(request: Request) -> list[str]:
    keys = (str(key) for key in request.meta)
    return sorted(
        key for key in keys if key not in DOWNLOAD_META_KEYS and not key.startswith("_")
    )
