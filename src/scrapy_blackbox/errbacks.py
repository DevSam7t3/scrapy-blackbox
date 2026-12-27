"""Learns about failed downloads from the errback of a request.

Scrapy tells no component when a request has finally failed. It only calls the
errback. So while a request is downloaded, its errback is replaced by one that
tells the recorder first. The original is put back as soon as the response
arrives or the errback is called, so the spider does not see the difference.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from inspect import iscoroutine
from typing import Any

from scrapy import Request
from twisted.python.failure import Failure


class FollowedErrback:
    """Stands in for the errback of one request, which can be None."""

    def __init__(
        self,
        request: Request,
        on_start: Callable[[Request, Failure], None],
        on_error: Callable[[Request], None],
    ) -> None:
        self._request = request
        self._on_start = on_start
        self._on_error = on_error
        self.original: Any = request.errback

    def __call__(self, failure: Failure) -> Any:
        restore_errback(self._request)
        self._on_start(self._request, failure)
        if self.original is None:
            self._on_error(self._request)
            # What Scrapy does with a request that has no errback.
            return failure
        try:
            output = self.original(failure)
        except BaseException:
            self._on_error(self._request)
            raise
        return self._finish(output) if iscoroutine(output) else output

    async def _finish(self, output: Awaitable[Any]) -> Any:
        try:
            return await output
        except BaseException:
            self._on_error(self._request)
            raise


def restore_errback(request: Request) -> None:
    """Undo the replacement, also in a copy of the request."""
    if isinstance(request.errback, FollowedErrback):
        request.errback = request.errback.original
