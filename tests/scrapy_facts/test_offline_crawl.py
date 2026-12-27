"""Whether a real crawl can run without the network."""

from __future__ import annotations

import asyncio
import socket
import urllib.request
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from scrapy import Request
from scrapy.http import Response
from web_poet import WebPage, field

from tests.conftest import Crawl
from tests.crawling import SiteSpider, offline
from tests.server import Site


def test_a_download_handler_can_serve_every_request(crawl: Crawl, site: Site) -> None:
    class Spider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            inline = await Request(self.site.url("/inline"))
            yield {"price": response.css(".price::text").get(), "inline": inline.url}

    result = crawl(Spider, offline())

    assert result.items() == [{"price": "9.50", "inline": site.url("/inline")}]
    assert not site.hits


class ConnectionBlockedError(OSError):
    pass


@pytest.fixture
def blocked_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop new connections and name lookups made through Python sockets."""

    def block(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionBlockedError("connections are blocked during replay")

    for method in ("connect", "connect_ex", "sendto", "sendmsg"):
        monkeypatch.setattr(socket.socket, method, block)
    for lookup in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        monkeypatch.setattr(socket, lookup, block)


@pytest.mark.usefixtures("blocked_connections")
def test_name_lookups_and_datagrams_are_blocked() -> None:
    with pytest.raises(ConnectionBlockedError):
        socket.create_connection(("localhost", 80))
    with pytest.raises(ConnectionBlockedError):
        socket.gethostbyname("localhost")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as datagrams:
        with pytest.raises(ConnectionBlockedError):
            datagrams.sendto(b"data", ("127.0.0.1", 9))
        with pytest.raises(ConnectionBlockedError):
            datagrams.sendmsg([b"data"], [], 0, ("127.0.0.1", 9))


class ConnectingSpider(SiteSpider):
    """Tries to leave the process with blocking and with asyncio code."""

    async def parse(self, response: Response) -> AsyncIterator[Any]:
        yield {"urllib": self.is_blocked_urllib()}
        yield {"asyncio": await self.is_blocked_asyncio()}

    def is_blocked_urllib(self) -> bool:
        try:
            direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            direct.open(self.site.url("/leak"), timeout=5)
        except OSError as error:
            return "blocked during replay" in str(error)
        return False

    async def is_blocked_asyncio(self) -> bool:
        try:
            await asyncio.open_connection("127.0.0.1", self.site.port)
        except ConnectionBlockedError:
            return True
        return False


@pytest.mark.usefixtures("blocked_connections")
def test_blocking_sockets_does_not_break_the_event_loop(
    crawl: Crawl, site: Site
) -> None:
    result = crawl(ConnectingSpider, offline())

    assert result.items() == [{"urllib": True}, {"asyncio": True}]
    assert result.stats["finish_reason"] == "finished"
    assert not site.hits


@pytest.mark.usefixtures("blocked_connections")
def test_blocking_sockets_also_stops_scrapy_downloads(crawl: Crawl, site: Site) -> None:
    result = crawl(SiteSpider, {"RETRY_ENABLED": False})

    assert result.requests("request_reached_downloader")
    assert "response_received" not in result.names()
    assert not site.hits


class ProductPage(WebPage[dict[str, Any]]):
    @field
    def price(self) -> str | None:
        return self.css(".price::text").get()


class PageObjectSpider(SiteSpider):
    def parse(self, response: Response, page: ProductPage) -> Iterator[Any]:
        yield {"price": page.price}


def test_page_objects_are_injected_offline_when_scrapy_poet_is_enabled(
    crawl: Crawl, site: Site
) -> None:
    result = crawl(PageObjectSpider, {"ADDONS": {"scrapy_poet.Addon": 300}} | offline())

    assert result.items() == [{"price": "9.50"}]
    assert not site.hits


def test_page_objects_are_missing_without_the_scrapy_poet_middleware(
    crawl: Crawl,
) -> None:
    result = crawl(PageObjectSpider, offline())

    assert result.items() == []
    assert result.stats["spider_exceptions/TypeError"] == 1
