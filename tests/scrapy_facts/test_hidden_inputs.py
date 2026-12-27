"""Which reads of a hidden input a replay could notice.

A dict subclass can report the access methods it overrides. Other methods,
copies and callback arguments go unnoticed, so the absence of a tracked read
does not prove that a value was unused.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
from scrapy import Request
from scrapy.http import Headers, Response

from tests.conftest import Crawl
from tests.crawling import SiteSpider


class TrackingDict(dict[str, Any]):
    def __init__(self, data: dict[str, Any]) -> None:
        super().__init__(data)
        self.reads: list[str] = []

    def __getitem__(self, key: str) -> Any:
        self.reads.append(key)
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self.reads.append(key)
        return super().get(key, default)


class TrackingHeaders(Headers):
    def __init__(self, data: dict[str, Any]) -> None:
        super().__init__(data)
        self.reads: list[str | bytes] = []

    def get(self, key: str | bytes, def_val: Any = None) -> bytes | None:
        self.reads.append(key)
        return super().get(key, def_val)


@pytest.fixture
def meta() -> TrackingDict:
    return TrackingDict({"token": "[redacted]"})


def test_direct_reads_of_meta_are_noticed(meta: TrackingDict) -> None:
    request = Request("http://example.com")
    # Request copies its meta argument into a plain dict, so set it afterwards.
    request._meta = meta

    assert request.meta["token"] == request.meta.get("token") == "[redacted]"
    assert meta.reads == ["token", "token"]


def test_direct_reads_of_headers_are_noticed() -> None:
    headers = TrackingHeaders({"Set-Cookie": "[redacted]"})
    response = Response("http://example.com")
    response.headers = headers

    assert response.headers.get("Set-Cookie") == b"[redacted]"
    assert headers.reads == ["Set-Cookie"]


def test_copying_meta_is_not_noticed(meta: TrackingDict) -> None:
    copied = Request("http://example.com", meta=meta)

    assert copied.meta["token"] == "[redacted]"
    assert meta.reads == []


@pytest.mark.parametrize(
    "read",
    [
        lambda meta: meta.pop("token"),
        lambda meta: meta.setdefault("token"),
        lambda meta: dict(meta.items())["token"],
    ],
    ids=["pop", "setdefault", "items"],
)
def test_other_ways_of_reading_are_not_noticed(
    meta: TrackingDict, read: Callable[[TrackingDict], str]
) -> None:
    assert read(meta) == "[redacted]"
    assert meta.reads == []


def test_callback_arguments_are_not_noticed(crawl: Crawl, meta: TrackingDict) -> None:
    """Scrapy unpacks cb_kwargs, so the callback receives plain values."""

    class Spider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            request = Request(self.site.url("/product"))
            request._cb_kwargs = meta
            yield request

        def parse(self, response: Response, token: str) -> Iterator[Any]:
            yield {"token": token}

    result = crawl(Spider)

    assert result.items() == [{"token": "[redacted]"}]
    assert meta.reads == []
