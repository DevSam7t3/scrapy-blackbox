from __future__ import annotations

import asyncio
from typing import Any

import pytest
from scrapy import Request
from twisted.python.failure import Failure

from scrapy_blackbox.errbacks import FollowedErrback, restore_errback

FAILURE = Failure(ValueError("download failed"))  # type: ignore[no-untyped-call]


def follow(errback: Any) -> tuple[Request, list[str]]:
    events: list[str] = []
    request = Request("http://a.example", errback=errback)
    request.errback = FollowedErrback(
        request,
        lambda *_: events.append("start"),
        lambda *_: events.append("error"),
    )
    return request, events


def call(request: Request) -> Any:
    assert request.errback is not None
    return request.errback(FAILURE)


def test_the_original_is_back_before_it_is_called() -> None:
    seen: list[Any] = []

    def errback(failure: Failure) -> list[int]:
        seen.append(request.errback)
        return [1]

    request, events = follow(errback)

    assert call(request) == [1]
    assert seen == [errback]
    assert events == ["start"]


def test_a_request_without_errback_still_fails() -> None:
    request, events = follow(None)

    assert call(request) is FAILURE
    assert request.errback is None
    assert events == ["start", "error"]


def test_errors_pass_through() -> None:
    def errback(failure: Failure) -> None:
        raise KeyError

    async def async_errback(failure: Failure) -> None:
        raise KeyError

    request, events = follow(errback)
    with pytest.raises(KeyError):
        call(request)
    assert events == ["start", "error"]

    request, events = follow(async_errback)
    with pytest.raises(KeyError):
        asyncio.run(call(request))
    assert events == ["start", "error"]


def test_a_copy_can_be_restored() -> None:
    def errback(failure: Failure) -> None:
        pass

    request, _ = follow(errback)
    copy = request.copy()
    restore_errback(copy)
    restore_errback(copy)

    assert copy.errback is errback
