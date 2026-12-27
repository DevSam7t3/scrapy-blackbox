"""How Scrapy identifies requests and links them to their parents."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from scrapy import Request
from scrapy.core.downloader.handlers.http11 import HTTP11DownloadHandler
from scrapy.http import Response

from tests.conftest import Crawl
from tests.crawling import SiteSpider, offline, product_response


def test_request_ids_are_too_large_for_a_database_integer() -> None:
    request = Request("http://example.com")

    assert request.id > 2**128
    assert request.parent_id is None


@pytest.mark.parametrize("path", ["/flaky", "/redirect"])
def test_retries_and_redirects_point_to_the_previous_attempt(
    crawl: Crawl, path: str
) -> None:
    class Spider(SiteSpider):
        start_path = path

    first, second = crawl(Spider).requests("request_reached_downloader")

    assert second.id != first.id
    assert second.parent_id == first.id


def test_requests_from_callbacks_and_errbacks_get_a_parent(crawl: Crawl) -> None:
    class Spider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"))
            yield Request(self.site.url("/missing"), errback=self.on_error)

        def parse(self, response: Response) -> Iterator[Request]:
            yield Request(self.site.url("/from-callback"), callback=self.ignore)

        def on_error(self, failure: Any) -> Iterator[Request]:
            yield Request(self.site.url("/from-errback"), callback=self.ignore)

        def ignore(self, response: Response) -> None:
            pass

    requests = {
        request.url.rpartition("/")[2]: request
        for request in crawl(Spider).requests("request_scheduled")
    }

    assert requests["from-callback"].parent_id == requests["product"].id
    assert requests["from-errback"].parent_id == requests["missing"].id


def test_copied_meta_does_not_copy_the_id(crawl: Crawl) -> None:
    class Spider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Request]:
            yield Request(
                self.site.url("/child"), meta=response.meta, callback=self.ignore
            )

        def ignore(self, response: Response) -> None:
            pass

    parent, child = crawl(Spider).requests("request_scheduled")

    assert child.id != parent.id
    assert child.parent_id == parent.id


def test_inline_requests_have_no_parent_and_are_not_scheduled(crawl: Crawl) -> None:
    class Spider(SiteSpider):
        async def parse(self, response: Response) -> None:
            await Request(self.site.url("/inline"))

    result = crawl(Spider)
    _, inline = result.requests("request_reached_downloader")

    assert inline.url.endswith("/inline")
    assert inline.parent_id is None
    assert inline not in result.requests("request_scheduled")


def test_ids_survive_the_disk_queue(crawl: Crawl, tmp_path: Path) -> None:
    class Spider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Request]:
            yield Request(self.site.url("/child"), callback=self.ignore)

        def ignore(self, response: Response) -> None:
            pass

    result = crawl(Spider, {"JOBDIR": str(tmp_path)})
    scheduled = result.requests("request_scheduled")
    downloaded = result.requests("request_reached_downloader")

    assert result.stats["scheduler/dequeued/disk"] == 2
    assert [(r.id, r.parent_id) for r in downloaded] == [
        (r.id, r.parent_id) for r in scheduled
    ]
    assert all(a is not b for a, b in zip(scheduled, downloaded, strict=True)), (
        "the disk queue builds new request objects"
    )


current_page: ContextVar[str | None] = ContextVar("current_page", default=None)


class MarkPageMiddleware:
    """Sets the current page before the callback starts.

    It must be the spider middleware nearest to the engine, because one that
    rejects a response, such as HttpErrorMiddleware, hides it from the others.
    """

    def process_spider_input(self, response: Response) -> None:
        current_page.set(response.url)


class InlineSpider(SiteSpider):
    """Awaits requests from every kind of callback that receives a response.

    The URL of each inline request starts with the URL of its page.
    """

    async def start(self) -> AsyncIterator[Any]:
        for number in range(3):
            for callback in (self.coroutine, self.returns_list, self.generator):
                url = self.site.url(f"/{callback.__name__}-{number}")
                yield Request(url, callback=callback)
        yield Request(self.site.url("/missing"), errback=self.on_rejected_status)

    async def coroutine(self, response: Response) -> None:
        await Request(f"{response.url}/inline")

    async def returns_list(self, response: Response) -> list[Any]:
        await Request(f"{response.url}/inline")
        return [{"url": response.url}]

    async def generator(self, response: Response) -> AsyncIterator[Any]:
        await Request(f"{response.url}/first")
        yield {"url": response.url}
        await asyncio.gather(
            *(self.fetch(f"{response.url}/together-{n}") for n in range(2))
        )
        yield {"url": response.url}
        await Request(f"{response.url}/last")

    async def on_rejected_status(self, failure: Any) -> None:
        await Request(f"{failure.value.response.url}/inline")

    async def fetch(self, url: str) -> Response:
        return await Request(url)


INLINE_REQUESTS = 3 * (1 + 1 + 4) + 1

# The page that each inline request was linked to, by URL.
Links = dict[str, str | None]


def is_inline(url: str) -> bool:
    return urlsplit(url).path.count("/") == 2


def correct_links(links: Links) -> Links:
    return {url: url.rpartition("/")[0] for url in links}


def link_settings(concurrency: int) -> dict[str, Any]:
    return {
        "SPIDER_MIDDLEWARES": {MarkPageMiddleware: 1},
        "CONCURRENT_REQUESTS_PER_DOMAIN": concurrency,
    }


@pytest.mark.parametrize("concurrency", [1, 16])
def test_downloader_middleware_sees_which_page_awaited_a_request(
    crawl: Crawl, concurrency: int
) -> None:
    links: Links = {}

    class ReadPageMiddleware:
        """Runs before the request can wait for a free slot."""

        def process_request(self, request: Request) -> None:
            if is_inline(request.url):
                links[request.url] = current_page.get()

    crawl(
        InlineSpider,
        link_settings(concurrency)
        | {"DOWNLOADER_MIDDLEWARES": {ReadPageMiddleware: 1}},
    )

    assert len(links) == INLINE_REQUESTS
    assert links == correct_links(links)


def test_a_waiting_request_loses_its_page_in_the_http_handler(crawl: Crawl) -> None:
    links: Links = {}

    class Handler(HTTP11DownloadHandler):
        async def download_request(self, request: Request) -> Response:
            if is_inline(request.url):
                links[request.url] = current_page.get()
            return await super().download_request(request)

    crawl(InlineSpider, link_settings(1) | {"DOWNLOAD_HANDLERS": {"http": Handler}})

    assert len(links) == INLINE_REQUESTS
    assert set(links.values()) == {None}


def test_a_waiting_request_can_get_the_wrong_page_in_a_fast_handler(
    crawl: Crawl,
) -> None:
    links: Links = {}

    def serve(request: Request) -> Response:
        if is_inline(request.url):
            links[request.url] = current_page.get()
        return product_response(request)

    crawl(InlineSpider, link_settings(1) | offline(serve))
    wrong = {url for url, page in correct_links(links).items() if links[url] != page}

    assert wrong
    assert all(links[url] is not None for url in wrong)


def test_an_errback_after_a_failed_download_is_never_marked(crawl: Crawl) -> None:
    """A known gap: Scrapy calls no spider middleware before such an errback."""
    marked: list[str] = []

    class Middleware:
        def process_spider_input(self, response: Response) -> None:
            marked.append(response.url)

    class Spider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request("http://127.0.0.1:1/", errback=self.on_error)

        async def on_error(self, failure: Any) -> None:
            await Request(self.site.url("/inline"))

    result = crawl(
        Spider, {"SPIDER_MIDDLEWARES": {Middleware: 1}, "RETRY_ENABLED": False}
    )

    assert result.requests("response_received")[0].url.endswith("/inline")
    assert marked == []
