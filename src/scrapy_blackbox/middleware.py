"""Records what goes into and comes out of each callback."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self
from uuid import uuid4
from weakref import WeakKeyDictionary

from scrapy import Request, Spider, signals
from scrapy.crawler import Crawler
from scrapy.http import Response, TextResponse
from scrapy.utils.project import data_path

from scrapy_blackbox.pages import JsonObject, RecordedPage, item_to_json, to_json
from scrapy_blackbox.store import PageWriter

logger = logging.getLogger(__name__)


class RecorderSpiderMiddleware:
    """Saves each page whose callback finished, with the items it yielded.

    An error in here is logged and counted, and never reaches the crawl.

    Request headers, cookies and ``meta`` are not saved, because they can hold
    secrets and nothing removes those yet.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._writer: PageWriter | None = None
        self._inputs: WeakKeyDictionary[Response, JsonObject] = WeakKeyDictionary()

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

    def process_spider_input(self, response: Response) -> None:
        """Copy the callback's arguments before the callback can change them."""
        if self._writer is None:
            return
        try:
            self._inputs[response] = to_json(response.cb_kwargs)
        except Exception as error:
            self._skip(response, f"its cb_kwargs cannot be saved: {error}")

    async def process_spider_output(
        self, response: Response | None, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        items: list[JsonObject] = []
        problem: Exception | None = None
        async for output in result:
            if not isinstance(output, Request) and problem is None:
                try:
                    items.append(item_to_json(output))
                except Exception as error:
                    problem = error
            yield output

        # Errback output has no response, or one that never reached a callback.
        if response is None or response not in self._inputs:
            return
        cb_kwargs = self._inputs.pop(response)
        if problem:
            self._skip(response, f"an item cannot be saved: {problem}")
        else:
            self._save(response, cb_kwargs, items)

    def process_spider_exception(
        self, response: Response | None, exception: Exception
    ) -> None:
        if response is not None and self._inputs.pop(response, None) is not None:
            self._skip(response, f"its callback failed: {exception!r}")

    def _save(
        self, response: Response, cb_kwargs: JsonObject, items: list[JsonObject]
    ) -> None:
        assert self._writer is not None
        callback = self._callback_name(response)
        if callback is None:
            self._skip(response, "its callback is not a method of the spider")
            return
        try:
            self._writer.add(
                RecordedPage(
                    url=response.url,
                    status=response.status,
                    content_type=_content_type(response),
                    encoding=_encoding(response),
                    body=response.body,
                    callback=callback,
                    cb_kwargs=cb_kwargs,
                    items=items,
                )
            )
        except Exception:
            logger.exception("Cannot save %s", response)
            self._count("pages_skipped")
        else:
            self._count("pages_recorded")

    def _callback_name(self, response: Response) -> str | None:
        """The name replay can use to find the callback again."""
        spider = self._crawler.spider
        assert response.request is not None
        callback = response.request.callback
        if callback is None:
            return "parse"
        name: str = getattr(callback, "__name__", "")
        return name if getattr(spider, name, None) == callback else None

    def _skip(self, response: Response, reason: str) -> None:
        logger.warning("Not recording %s: %s", response, reason)
        self._count("pages_skipped")

    def _count(self, name: str) -> None:
        self._crawler.stats.inc_value(f"blackbox/{name}")


def _content_type(response: Response) -> str:
    return (response.headers.get("Content-Type") or b"").decode("latin-1")


def _encoding(response: Response) -> str | None:
    return response.encoding if isinstance(response, TextResponse) else None
