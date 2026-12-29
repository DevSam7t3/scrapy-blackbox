"""What a replay restores, and what it refuses to do."""

from __future__ import annotations

import asyncio
import socket
import sqlite3
import sys
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any, ClassVar

import pytest
from scrapy import Request
from scrapy.http import HtmlResponse, Response
from scrapy.http.request import NO_CALLBACK
from web_poet import HttpClient, HttpResponse, WebPage, field

from scrapy_blackbox.replay import PageResult, ReplayOptions, replay
from scrapy_blackbox.replay.compare import Outcome
from tests.conftest import Crawl
from tests.crawling import CrawlThread, SiteSpider, offline
from tests.integration.conftest import Record, Replay, recorder_settings, recordings
from tests.integration.spiders import BrokenProductSpider, ProductSpider

POET = {"ADDONS": {"scrapy_poet.Addon": 300}}


def change(path: Path, sql: str) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute(sql).rowcount


def record_with(crawl: Crawl, spider: Any, folder: Path, **settings: Any) -> Path:
    addons = settings.pop("ADDONS", {})
    merged = recorder_settings(folder)
    merged["ADDONS"] |= addons
    crawl(spider, merged | settings)
    (path,) = recordings(folder)
    return path


# Inline requests


class InlineSpider(SiteSpider):
    path: ClassVar[str] = "/stock"

    async def parse(self, response: Response) -> AsyncIterator[Any]:
        # Copied meta must not make replay serve the parent page again.
        inline = await Request(self.site.url(self.path), meta=response.meta)
        yield {"url": inline.url, "price": inline.css(".price::text").get()}


@pytest.mark.parametrize("path", ["/stock", "/redirect", "/flaky"])
@pytest.mark.parametrize("level", ["full", "failures"])
def test_an_inline_request_gets_its_recorded_answer(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path, path: str, level: str
) -> None:
    class Spider(InlineSpider):
        pass

    Spider.path = path
    recording = record_with(crawl, Spider, tmp_path, BLACKBOX_RECORD=level)

    (result,) = replay_offline(Spider, recording)

    assert (result.outcome, result.error) == (Outcome.SAME, None)
    assert result.items[0]["price"] == "9.50"


@pytest.mark.parametrize("path", ["/stock", "/redirect", "/flaky"])
def test_an_awaited_follow_request_gets_its_recorded_answer(
    record: Record, replay_offline: Replay, path: str
) -> None:
    class Spider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            # Scrapy sets the parent of this request itself.
            stock = await response.follow(path)
            yield {"price": stock.css(".price::text").get()}

    (result,) = replay_offline(Spider, record(Spider))

    assert (result.outcome, result.error) == (Outcome.SAME, None)
    assert result.items[0]["price"] == "9.50"


async def next_page(spider: Any, response: Response) -> Any:
    return await response.follow("/stock?page=2")


async def follow_twice(spider: Any, response: Response) -> Any:
    page = await response.follow("/stock?page=2")
    return await page.follow("/stock?page=3")


async def replace_after(spider: Any, response: Response) -> Any:
    request = Request(spider.site.url("/stock?page=2"))
    await request
    return await request.replace(url=spider.site.url("/stock?page=3"))


async def replace_meanwhile(spider: Any, response: Response) -> Any:
    request = Request(spider.site.url("/stock?page=2"))
    others = [
        request.replace(url=spider.site.url(f"/stock?page={number}"))
        for number in (3, 4)
    ]
    download = spider.crawler.engine.download_async
    pages = await asyncio.gather(*map(download, (request, *others)))
    assert [page.url[-1] for page in pages] == ["2", "3", "4"]
    return pages[-1]


@pytest.mark.parametrize(
    "load", [next_page, follow_twice, replace_after, replace_meanwhile]
)
def test_requests_that_come_from_others_get_their_own_answers(
    record: Record, replay_offline: Replay, load: Any
) -> None:
    class Spider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            page = await load(self, response)
            yield {"url": page.url, "price": page.css(".price::text").get()}

    path = record(Spider)
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT kind, state, parent_id FROM requests WHERE url LIKE '%/stock%'"
        ).fetchall()
        ((start_id,),) = connection.execute(
            "SELECT id FROM requests WHERE kind = 'start'"
        ).fetchall()

    assert set(rows) == {("inline", "done", start_id)}
    (result,) = replay_offline(Spider, path)
    assert (result.outcome, result.error) == (Outcome.SAME, None)


class TokenMiddleware:
    """Gets something for a request before it is downloaded."""

    def __init__(self, crawler: Any) -> None:
        self.crawler = crawler

    @classmethod
    def from_crawler(cls, crawler: Any) -> TokenMiddleware:
        return cls(crawler)

    async def process_request(self, request: Request) -> None:
        if not request.url.endswith("/token"):
            url = self.crawler.spider.site.url("/token")
            token = request.replace(url=url, callback=NO_CALLBACK)
            await self.crawler.engine.download_async(token)


def test_a_middleware_that_downloads_something_first_does_not_hide_the_page(
    crawl: Crawl, tmp_path: Path, replay_offline: Replay
) -> None:
    middlewares = {TokenMiddleware: 100}
    path = record_with(
        crawl, ProductSpider, tmp_path, DOWNLOADER_MIDDLEWARES=middlewares
    )

    (result,) = replay_offline(ProductSpider, path)

    assert result.page.url.endswith("/product")
    assert result.items
    assert result.outcome is Outcome.SAME


def test_an_old_recording_finds_answers_by_url(
    record: Record, replay_offline: Replay
) -> None:
    path = record(InlineSpider)
    change(path, "UPDATE requests SET fingerprint = NULL")

    (result,) = replay_offline(InlineSpider, path)

    assert result.outcome is Outcome.SAME


def test_repeated_inline_requests_get_their_answers_in_order(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path
) -> None:
    class PollingSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            for _ in range(3):
                inline = await Request(self.site.url("/poll"), dont_filter=True)
                yield {"text": inline.text}
            url = self.site.url
            both = await asyncio.gather(
                self.fetch(Request(url("/a"))),
                self.fetch(Request(url("/a"), method="POST", body=b"x")),
            )
            yield {"both": both}

        async def fetch(self, request: Request) -> str:
            response: Any = await request
            return str(response.text)

    served: list[str] = []

    def serve(request: Request) -> Response:
        served.append(request.url)
        text = f"{len(served)} {request.method}"
        return HtmlResponse(request.url, body=text, encoding="utf-8", request=request)

    path = record_with(crawl, PollingSpider, tmp_path, **offline(serve))

    (result,) = replay_offline(PollingSpider, path)

    assert [item.get("text") for item in result.items[:3]] == [
        "2 GET",
        "3 GET",
        "4 GET",
    ]
    assert result.outcome is Outcome.SAME


def test_a_failed_inline_request_fails_in_the_same_way(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path
) -> None:
    class CarefulSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            try:
                await Request("http://127.0.0.1:1/closed")
            except Exception as error:
                yield {"error": type(error).__name__}

    path = record_with(crawl, CarefulSpider, tmp_path, RETRY_TIMES=1)

    (result,) = replay_offline(CarefulSpider, path)

    assert result.items == [{"error": "DownloadConnectionRefusedError"}]
    assert result.outcome is Outcome.SAME


class CatchingSpider(SiteSpider):
    path: ClassVar[str] = "/stock"

    async def parse(self, response: Response) -> AsyncIterator[Any]:
        try:
            status = (await Request(self.site.url(self.path))).status
        except Exception:
            status = None
        yield {"status": status}


def test_an_inline_request_that_was_not_recorded_cannot_be_answered(
    record: Record, replay_offline: Replay
) -> None:
    class ChangedSpider(CatchingSpider):
        path = "/new?token=made-up"

    (result,) = replay_offline(ChangedSpider, record(CatchingSpider))

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error
    assert "/new?token=[redacted]> is not in the recording" in result.error


def test_an_inline_page_without_a_body_is_named(
    record: Record, replay_offline: Replay
) -> None:
    path = record(CatchingSpider)
    change(path, "UPDATE pages SET body_hash = NULL WHERE url LIKE '%/stock'")

    (result,) = replay_offline(CatchingSpider, path)

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error
    assert "/stock> has no saved page" in result.error


# The network


def fetch(url: str) -> str:
    try:
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return str(direct.open(url, timeout=5).status)
    except OSError as error:
        return str(error)


class ConnectingSpider(SiteSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        yield {"status": fetch(self.site.url("/leak"))}


def test_a_connection_is_blocked_and_reported(
    record: Record, replay_offline: Replay, caplog: pytest.LogCaptureFixture
) -> None:
    (result,) = replay_offline(ConnectingSpider, record(ConnectingSpider))

    assert "Connections are blocked during a replay" in result.items[0]["status"]
    assert result.outcome is Outcome.UNCERTAIN
    assert result.doubts[0].startswith("it tried to connect to 127.0.0.1:")
    assert "The replay blocked a connection to 127.0.0.1:" in caplog.text


def test_code_that_runs_when_the_spider_closes_cannot_connect(
    record: Record, replay_offline: Replay, caplog: pytest.LogCaptureFixture
) -> None:
    class ReportingSpider(ProductSpider):
        def closed(self, reason: str) -> None:
            fetch(self.site.url("/webhook"))

    (result,) = replay_offline(ReportingSpider, record(ReportingSpider))

    assert result.outcome is Outcome.SAME
    assert "The replay blocked a connection" in caplog.text


def test_a_lookup_in_a_thread_belongs_to_the_running_page(
    record: Record, replay_offline: Replay
) -> None:
    class LookingUpSpider(SiteSpider):
        is_replayed: ClassVar[bool] = False

        async def parse(self, response: Response) -> AsyncIterator[Any]:
            if self.is_replayed:
                loop = asyncio.get_running_loop()
                await loop.getaddrinfo("shop.example", 80)
            yield {"a": 1}

    class ChangedSpider(LookingUpSpider):
        is_replayed = True

    (result,) = replay_offline(ChangedSpider, record(LookingUpSpider))

    assert result.outcome is Outcome.UNCERTAIN
    assert result.doubts == ["it tried to connect to shop.example:80"]


def test_connections_work_again_after_a_replay(
    record: Record, crawl_thread: CrawlThread
) -> None:
    before = (dict(vars(socket.socket)), socket.getaddrinfo)
    path = record(ProductSpider)

    class FailingSpider(ProductSpider):
        def __init__(self, **kwargs: Any) -> None:
            raise RuntimeError("no spider")

    with pytest.raises(RuntimeError, match="no spider"):
        crawl_thread.run(replay(FailingSpider, path))

    assert (dict(vars(socket.socket)), socket.getaddrinfo) == before


# The state of the spider


class StatefulSpider(SiteSpider):
    currency: str

    async def start(self) -> AsyncIterator[Any]:
        self.currency = "EUR"
        yield Request(self.site.url("/product"))

    def parse(self, response: Response) -> Iterator[Any]:
        yield {"currency": self.currency}


def test_an_attribute_that_start_sets_is_named(
    record: Record, replay_offline: Replay
) -> None:
    (result,) = replay_offline(StatefulSpider, record(StatefulSpider))

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error
    assert "no attribute 'currency'" in result.error
    assert "blackbox_replay_setup()" in result.error


def test_the_error_of_another_object_is_not_the_spiders(
    record: Record, replay_offline: Replay
) -> None:
    class CrashingSpider(ProductSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"name": response.css(".gone::text").get().strip()}  # type: ignore[union-attr]

    (result,) = replay_offline(CrashingSpider, record(ProductSpider))

    assert result.outcome is Outcome.BROKEN


@pytest.mark.parametrize("is_async", [False, True])
def test_the_setup_method_replaces_start(
    record: Record, replay_offline: Replay, is_async: bool
) -> None:
    class PreparedSpider(StatefulSpider):
        def blackbox_replay_setup(self) -> Any:
            if is_async:
                return self.set_up_later()
            self.currency = "EUR"
            return None

        async def set_up_later(self) -> None:
            await asyncio.sleep(0)
            self.currency = "EUR"

    (result,) = replay_offline(PreparedSpider, record(PreparedSpider))

    assert result.outcome is Outcome.SAME


def test_a_setup_method_that_fails_is_the_reason_for_every_page(
    record: Record, replay_offline: Replay
) -> None:
    class UnpreparedSpider(StatefulSpider):
        def blackbox_replay_setup(self) -> None:
            raise ValueError("no currency")

    (result,) = replay_offline(UnpreparedSpider, record(UnpreparedSpider))

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error == "blackbox_replay_setup() raised ValueError('no currency')"


# Arguments, headers and the request


class ArgumentSpider(SiteSpider):
    category = "none"
    api_key = "none"

    def parse(self, response: Response) -> Iterator[Any]:
        yield {"category": self.category, "has_key": self.api_key == "none"}


def test_the_spider_gets_the_arguments_of_the_recorded_run(
    record: Record,
    crawl_thread: CrawlThread,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options = ["-a", "category=relays", "-aapi_key=made-up"]
    monkeypatch.setattr(sys, "argv", ["scrapy", "crawl", "site", *options])
    path = record(ArgumentSpider)

    def run(**arguments: Any) -> PageResult:
        options = ReplayOptions(spider_args=arguments)
        report = crawl_thread.run(replay(ArgumentSpider, path, None, options))
        (result,) = report.pages
        return result

    saved, replaced = run(), run(category="lamps", api_key="none")

    assert saved.items == [{"category": "relays", "has_key": False}]
    assert saved.doubts == ["spider argument 'api_key': redacted"]
    assert replaced.items == [{"category": "lamps", "has_key": True}]
    assert replaced.doubts == []


def test_a_hidden_header_matters_only_if_it_was_read(
    record: Record, replay_offline: Replay
) -> None:
    class CookieSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"cookie": (response.headers.get("set-cookie") or b"").decode()}

    class RequestHeaderSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            assert response.request is not None
            yield {"agent": str(response.request.headers.get("User-Agent"))}

    path = record(ProductSpider)
    (unread,) = replay_offline(BrokenProductSpider, path)
    (read,) = replay_offline(CookieSpider, path)
    (request_read,) = replay_offline(RequestHeaderSpider, path)

    assert (unread.outcome, unread.doubts) == (Outcome.BROKEN, [])
    assert read.outcome is Outcome.UNCERTAIN
    assert read.doubts == ["it read response.headers['set-cookie'], which is not saved"]
    assert request_read.doubts == [
        "it read response.request.headers['User-Agent'], which is not saved"
    ]


def test_the_method_of_the_request_is_restored(
    record: Record, replay_offline: Replay
) -> None:
    class PostingSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/search"), method="POST")

        def parse(self, response: Response) -> Iterator[Any]:
            assert response.request is not None
            yield {"method": response.request.method}

    (result,) = replay_offline(PostingSpider, record(PostingSpider))

    assert result.items == [{"method": "POST"}]
    assert (result.outcome, result.doubts) == (Outcome.SAME, [])


def test_ignored_fields_do_not_count(record: Record, replay_offline: Replay) -> None:
    settings = {"BLACKBOX_IGNORE_FIELDS": ["price"]}

    (result,) = replay_offline(BrokenProductSpider, record(ProductSpider), settings)

    assert result.outcome is Outcome.SAME


# Page objects of scrapy-poet


class ProductPage(WebPage[dict[str, Any]]):
    @field
    def price(self) -> str | None:
        return self.css(".price::text").get()


class ChangedPage(ProductPage):
    @field
    def price(self) -> str | None:
        return self.css(".price-old::text").get()


class PageObjectSpider(SiteSpider):
    def parse(self, response: Response, page: ProductPage) -> Iterator[Any]:
        yield {"price": page.price}


class ChangedPageObjectSpider(SiteSpider):
    def parse(self, response: Response, page: ChangedPage) -> Iterator[Any]:
        yield {"price": page.price}


def test_page_objects_are_made_again(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path
) -> None:
    path = record_with(crawl, PageObjectSpider, tmp_path, **POET)

    (same,) = replay_offline(PageObjectSpider, path, POET)
    (broken,) = replay_offline(ChangedPageObjectSpider, path, POET)

    assert (same.outcome, same.items) == (Outcome.SAME, [{"price": "9.50"}])
    assert (broken.outcome, broken.doubts) == (Outcome.BROKEN, [])


class FailingPage(ProductPage):
    def __init__(self, response: HttpResponse) -> None:
        raise LookupError("no stock page")


class FailingPageSpider(SiteSpider):
    def parse(self, response: Response, page: FailingPage) -> Iterator[Any]:
        yield {"price": page.price}


def test_a_page_object_that_cannot_be_made_is_the_reason(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path
) -> None:
    path = record_with(crawl, PageObjectSpider, tmp_path, **POET)

    (result,) = replay_offline(FailingPageSpider, path, POET)

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error == "LookupError('no stock page')"


class FetchingSpider(SiteSpider):
    async def parse(
        self, response: Response, page: ProductPage, http: HttpClient
    ) -> AsyncIterator[Any]:
        more = await http.get(self.site.url("/more"))
        yield {"price": page.price, "more": more.css(".price::text").get()}


def test_a_page_object_can_fetch_recorded_pages(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path
) -> None:
    path = record_with(crawl, FetchingSpider, tmp_path, **POET)

    (result,) = replay_offline(FetchingSpider, path, POET)

    assert (result.outcome, result.error) == (Outcome.SAME, None)
