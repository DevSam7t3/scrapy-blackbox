"""Small components that tell the recorder what passes through Scrapy.

They only observe. Each one sits at the very end of its chain, so that no other
middleware can come between it and the spider, the engine or the downloader.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from time import monotonic
from typing import Any, Self

from scrapy import Request
from scrapy.crawler import Crawler
from scrapy.exceptions import NotConfigured
from scrapy.http import Response

from scrapy_blackbox.errbacks import restore_errback
from scrapy_blackbox.recorder import Recorder


class _Observer:
    """A component that needs the recorder, and does nothing without it."""

    def __init__(self, recorder: Recorder) -> None:
        self._recorder = recorder

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        recorder = crawler.get_extension(Recorder)
        if recorder is None:
            raise NotConfigured
        return cls(recorder)


class CallbackObserver(_Observer):
    """The spider middleware nearest to the spider.

    It sees items exactly as the callback yielded them.
    """

    def process_spider_input(self, response: Response) -> None:
        self._recorder.callback_starts(response)

    async def process_spider_output(
        self, response: Response | None, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        record = self._recorder.record_for(response)
        outputs = aiter(result)
        while True:
            # Only the time inside the callback counts, not the time that the
            # engine takes between two outputs.
            started_at = monotonic()
            try:
                output = await anext(outputs)
            except StopAsyncIteration:
                self._recorder.callback_completed(record)
                return
            finally:
                self._recorder.callback_ran(record, monotonic() - started_at)
            if isinstance(output, Request):
                self._recorder.request_yielded(record, output)
            elif output is not None:
                self._recorder.item_yielded(record, output)
            yield output

    def process_spider_exception(
        self, response: Response | None, exception: Exception
    ) -> None:
        self._recorder.callback_failed(response, exception)


class OutputObserver(_Observer):
    """The spider middleware nearest to the engine.

    It sees what the other spider middlewares left, and which callback is about
    to run.
    """

    def process_spider_input(self, response: Response) -> None:
        self._recorder.response_enters(response)

    async def process_spider_output(
        self, response: Response | None, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        record = self._recorder.record_for(response)
        async for output in result:
            if isinstance(output, Request):
                self._recorder.request_passed(record, output)
            elif output is not None:
                self._recorder.item_passed(record, output)
            yield output
        self._recorder.output_finished(record)

    def process_spider_exception(
        self, response: Response | None, exception: Exception
    ) -> None:
        # No other middleware recovered from the error, so nothing will follow.
        self._recorder.middleware_failed(response, exception)
        self._recorder.output_finished(self._recorder.record_for(response))


class RequestObserver(_Observer):
    """The downloader middleware nearest to the engine."""

    def process_request(self, request: Request) -> None:
        self._recorder.request_starts(request)

    def process_response(self, request: Request, response: Response) -> Response:
        restore_errback(request)
        return response

    def process_exception(self, request: Request, exception: Exception) -> None:
        # The other middlewares were asked first, and none of them retried it.
        self._recorder.inline_request_failed(request, exception)


class AttemptObserver(_Observer):
    """The downloader middleware nearest to the downloader."""

    def process_exception(self, request: Request, exception: Exception) -> None:
        self._recorder.attempt_failed(request, exception)


class ItemObserver(_Observer):
    """The first item pipeline."""

    def process_item(self, item: Any) -> Any:
        self._recorder.item_enters_pipelines(item)
        return item
