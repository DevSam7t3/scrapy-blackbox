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
from scrapy.exceptions import NotConfigured
from scrapy.http import Response, TextResponse
from scrapy.utils.project import data_path

from scrapy_blackbox.codec import Encoder, JsonObject
from scrapy_blackbox.config import BodyMode, Config, RecordLevel, is_enabled
from scrapy_blackbox.inputs import CallbackInput, InputReader
from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.policy import META_KEY, Decision, Policy
from scrapy_blackbox.responses import content_type, encoding, response_class_name
from scrapy_blackbox.store import PageWriter

logger = logging.getLogger(__name__)


class RecorderSpiderMiddleware:
    """Saves each page whose callback finished, with the items it yielded.

    An error in here is logged and counted, and never reaches the crawl.

    Only the "full" level is supported so far. Requests with another level, or
    without a body, are counted but not saved.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._config = Config.from_settings(crawler.settings)
        self._policy = Policy(self._config)
        self._redactor = self._config.redactor()
        self._encoder = Encoder(self._redactor)
        self._input_reader = InputReader(self._redactor)
        self._writer: PageWriter | None = None
        self._inputs: WeakKeyDictionary[Response, CallbackInput] = WeakKeyDictionary()
        self._unfinished_pages = 0

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        if not is_enabled(crawler.settings):
            raise NotConfigured
        middleware = cls(crawler)
        crawler.signals.connect(middleware.spider_opened, signals.spider_opened)
        crawler.signals.connect(middleware.spider_closed, signals.spider_closed)
        return middleware

    def spider_opened(self, spider: Spider) -> None:
        started_at = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        file_name = f"{started_at}-{uuid4().hex[:6]}.db"
        path = Path(data_path(self._config.dir)) / spider.name / file_name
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
                "Pages not recorded, because the output of their callback was not "
                "read to the end: %d",
                self._unfinished_pages,
            )
            self._count("pages_skipped", self._unfinished_pages)

    def process_spider_input(self, response: Response) -> None:
        if self._writer is None:
            self._count("pages_skipped")
            return
        try:
            decision = self._policy.decide(response.meta.get(META_KEY))
            if not _is_selected(decision):
                self._count("pages_not_selected")
                return
            self._check_body(response)
            spider = self._crawler.spider
            assert spider is not None
            callback_input = self._input_reader.read(response, spider, decision.redact)
        except Exception as error:
            self._skip(response, repr(error))
        else:
            self._inputs[response] = callback_input
            self._unfinished_pages += 1

    async def process_spider_output(
        self, response: Response | None, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        items: list[JsonObject] = []
        problem: str | None = None
        is_recorded = response is not None and response in self._inputs
        async for output in result:
            # Scrapy allows callbacks to yield None, and ignores it.
            is_item = output is not None and not isinstance(output, Request)
            if is_recorded and is_item and problem is None:
                try:
                    items.append(self._encoder.item(output))
                except Exception as error:
                    # Keep only the text. The exception refers to this frame, and
                    # so to the response. Scrapy pauses the crawl when too many
                    # responses stay in memory.
                    problem = f"an item cannot be saved: {error!r}"
            yield output

        # An errback has no response, or one that never reached a callback.
        callback_input = self._finish(response)
        if response is None or callback_input is None:
            return
        if problem is not None:
            self._skip(response, problem)
            return
        try:
            self._save(response, callback_input, items)
        except Exception as error:
            self._skip(response, repr(error))
        else:
            self._count("pages_recorded")

    def process_spider_exception(
        self, response: Response | None, exception: Exception
    ) -> None:
        if response is not None and self._finish(response) is not None:
            self._skip(response, f"its callback failed: {exception!r}")

    def _check_body(self, response: Response) -> None:
        """Raise ``ValueError`` if the safety limits do not allow the body."""
        problem = self._policy.body_problem(
            content_type(response),
            len(response.body),
            is_text=isinstance(response, TextResponse),
        )
        if problem:
            raise ValueError(f"the body is not allowed: {problem}")

    def _finish(self, response: Response | None) -> CallbackInput | None:
        if response is None:
            return None
        callback_input = self._inputs.pop(response, None)
        if callback_input is not None:
            self._unfinished_pages -= 1
        return callback_input

    def _save(
        self,
        response: Response,
        callback_input: CallbackInput,
        items: list[JsonObject],
    ) -> None:
        if self._writer is None:
            raise RuntimeError("the recording is already closed")
        self._writer.add(
            RecordedPage(
                url=callback_input.url,
                status=response.status,
                response_class=response_class_name(response),
                content_type=self._redactor.url(content_type(response)),
                encoding=encoding(response),
                body=response.body,
                callback=callback_input.callback,
                cb_kwargs=callback_input.cb_kwargs,
                meta=callback_input.meta,
                items=items,
                losses=callback_input.losses,
            )
        )

    def _skip(self, response: Response, reason: str) -> None:
        # Log handlers can keep their arguments, so do not give them the response.
        page = self._redactor.url(response.url)
        logger.warning("Not recording %s: %s", page, self._redactor.text(reason))
        self._count("pages_skipped")

    def _count(self, name: str, count: int = 1) -> None:
        self._crawler.stats.inc_value(f"blackbox/{name}", count)


def _is_selected(decision: Decision) -> bool:
    return decision.record is RecordLevel.FULL and decision.body is not BodyMode.NONE
