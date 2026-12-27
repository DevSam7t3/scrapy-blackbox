"""How Scrapy identifies requests and links them to their parents."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request
from scrapy.http import Response

from tests.conftest import Crawl
from tests.crawling import SiteSpider, offline, product_response
from tests.server import Site

SQLITE_MAX_INTEGER = 2**63 - 1


def test_request_ids_do_not_fit_in_a_sqlite_integer() -> None:
    request = Request("http://example.com")

    assert request.id > SQLITE_MAX_INTEGER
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
    """Sets the current page before each step of the callback's output."""

    async def process_spider_output(
        self, response: Response, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        steps = aiter(result)
        while True:
            token = current_page.set(response.url)
            try:
                output = await anext(steps)
            except StopAsyncIteration:
                return
            finally:
                current_page.reset(token)
            yield output


class InlineSpider(SiteSpider):
    """Each of three pages awaits one request alone and two together."""

    async def start(self) -> AsyncIterator[Any]:
        for number in range(3):
            yield Request(self.site.url(f"/{number}"))

    async def parse(self, response: Response) -> AsyncIterator[Any]:
        await Request(f"{response.url}/alone")
        yield {"url": response.url}
        await asyncio.gather(
            *(self.fetch(f"{response.url}/together-{n}") for n in range(2))
        )

    async def fetch(self, url: str) -> Response:
        return await Request(url)


def expected_pages(site: Site) -> dict[str, str]:
    return {
        site.url(f"/{number}/{name}"): site.url(f"/{number}")
        for number in range(3)
        for name in ("alone", "together-0", "together-1")
    }


def inline_only(pages: dict[str, str | None]) -> dict[str, str | None]:
    return {url: page for url, page in pages.items() if url.count("/") > 3}


def throttle(concurrency: int) -> dict[str, Any]:
    return {
        "SPIDER_MIDDLEWARES": {MarkPageMiddleware: 1100},
        "CONCURRENT_REQUESTS_PER_DOMAIN": concurrency,
    }


@pytest.mark.parametrize(("concurrency", "is_linked"), [(1, False), (16, True)])
def test_download_handler_loses_the_page_when_requests_wait_for_a_slot(
    crawl: Crawl, site: Site, concurrency: int, is_linked: bool
) -> None:
    pages: dict[str, str | None] = {}

    def serve(request: Request) -> Response:
        pages[request.url] = current_page.get()
        return product_response(request)

    crawl(InlineSpider, throttle(concurrency) | offline(serve))

    assert (inline_only(pages) == expected_pages(site)) is is_linked


@pytest.mark.parametrize("concurrency", [1, 16])
def test_downloader_middleware_always_sees_which_page_awaited_a_request(
    crawl: Crawl, site: Site, concurrency: int
) -> None:
    pages: dict[str, str | None] = {}

    class ReadPageMiddleware:
        """Runs before the request can wait for a free slot."""

        def process_request(self, request: Request) -> None:
            pages[request.url] = current_page.get()

    crawl(
        InlineSpider,
        throttle(concurrency) | {"DOWNLOADER_MIDDLEWARES": {ReadPageMiddleware: 1}},
    )

    assert inline_only(pages) == expected_pages(site)
