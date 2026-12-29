"""Every answer of ``why`` and ``show``, from a real recorded crawl."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request, Spider, signals
from scrapy.exceptions import DropItem, IgnoreRequest
from scrapy.http import Response

from scrapy_blackbox.limits import LimitStep
from scrapy_blackbox.recorder import Recorder
from tests.commands import execute
from tests.conftest import Crawl
from tests.crawling import CrawlThread, SiteSpider
from tests.integration.conftest import recorder_settings, recordings
from tests.integration.spiders import ProductSpider
from tests.recordings import query
from tests.server import PRODUCT_PAGE, Site, running_site

NOTHING_LISTENS_HERE = "http://127.0.0.1:1/closed"


class ShopSpider(SiteSpider):
    """Each link of the listing ends in another way."""

    allowed_domains = ("127.0.0.1",)

    async def start(self) -> AsyncIterator[Any]:
        yield Request(self.site.url("/listing"), self.parse_listing)

    def parse_listing(self, response: Response) -> Iterator[Any]:
        names = "good flaky redirect empty crash dropped broken removed no-price"
        for name in [*names.split(), "missing", "many", "query?b=2&token=secret"]:
            yield Request(self.site.url(f"/{name}"), self.parse_product)
        for name in ("twice?a=1&b=2", "twice?b=2&a=1"):
            yield Request(self.site.url(f"/{name}"), self.parse_product)
        for name in ("both?n=1", "both?n=2"):
            yield Request(self.site.url(f"/{name}"), self.parse_product)
        yield Request(self.site.url("/too-deep"), meta={"filter": True})
        yield Request(self.site.url("/ignored"), meta={"ignore": True})
        yield Request("http://elsewhere.example/page")
        yield Request(NOTHING_LISTENS_HERE)
        yield Request(self.site.url("/inline-page"), self.parse_inline)
        yield Request(self.site.url("/missing?errback"), errback=self.on_error)

    def parse_product(self, response: Response) -> Iterator[Any]:
        name = response.url.partition("?")[0].rpartition("/")[2]
        if name == "crash":
            raise ValueError("no price on this page")
        if name == "many":
            for number in range(8):
                yield {"name": "dropped" if number == 6 else "many", "price": number}
        elif name != "empty":
            price = None if name == "no-price" else "9.50"
            yield {"name": name, "price": price, "text": "\x1b[31mred"}

    async def parse_inline(self, response: Response) -> list[Any]:
        await Request(self.site.url("/inline"))
        return [{"name": "inline", "price": 1}]

    def on_error(self, failure: Any) -> None:
        raise KeyError("status")


class Filter:
    async def process_spider_output(
        self, response: Response, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        async for output in result:
            if isinstance(output, Request):
                if not output.meta.get("filter"):
                    yield output
            elif output["name"] != "removed":
                yield output


class Ignore:
    def process_request(self, request: Request) -> None:
        if request.meta.get("ignore"):
            raise IgnoreRequest("Forbidden by robots.txt")


class Pipeline:
    def process_item(self, item: Any) -> Any:
        if item["name"] == "dropped":
            raise DropItem("sold out")
        if item["name"] == "broken":
            raise RuntimeError("the database is down")
        return item


Why = Callable[..., tuple[int, str]]


@pytest.fixture(scope="module")
def shop(
    crawl_thread: CrawlThread, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[Path, Site]]:
    folder = tmp_path_factory.mktemp("shop")
    settings = recorder_settings(folder) | {
        "BLACKBOX_REQUIRED_FIELDS": {"*": ["price"]},
        "DOWNLOADER_MIDDLEWARES": {Ignore: 1},
        "ITEM_PIPELINES": {Pipeline: 1},
        "RETRY_TIMES": 1,
        "SPIDER_MIDDLEWARES": {Filter: 500},
    }
    with running_site() as site:
        crawl_thread.crawl(ShopSpider, settings, site=site)
        yield folder, site


@pytest.fixture
def why(shop: tuple[Path, Site], capsys: pytest.CaptureFixture[str]) -> Why:
    """Ask why, and return the exit code and the output."""
    folder, site = shop

    def ask(path: str, *options: str, command: str = "why") -> tuple[int, str]:
        url = path if "://" in path else site.url(path)
        code = execute(folder, command, "site", url, *options)
        return code, capsys.readouterr().out

    return ask


@pytest.mark.parametrize(
    ("path", "answer", "expected"),
    [
        # 1
        ("/unknown", "never_seen", "Never seen in run"),
        # 2
        ("/too-deep", "filtered", "yielded, but never scheduled"),
        # 3
        (
            "http://elsewhere.example/page",
            "offsite",
            'offsite, because "elsewhere.example" is not in allowed_domains',
        ),
        # 4
        ("/twice?b=2&a=1", "duplicate", "usually as a duplicate"),
        # 5 needs a crawl of its own, below.
        # 6
        (NOTHING_LISTENS_HERE, "download_failed", "the download failed. "),
        # 7
        ("/missing", "status_rejected", "the server answered 404"),
        # 8
        (
            "/crash",
            "callback_error",
            "parse_product raised ValueError: no price on this page",
        ),
        # 9
        ("/empty", "nothing_yielded", "parse_product yielded nothing"),
        # 10
        (
            "/dropped",
            "item_lost",
            "the item was dropped by a pipeline. DropItem: sold out",
        ),
        (
            "/broken",
            "item_lost",
            "failed in a pipeline. RuntimeError: the database is down",
        ),
        ("/removed", "item_lost", "the item was removed by a spider middleware"),
        ("/many", "item_lost", "1 of 8 items were lost"),
        # 11
        ("/no-price", "missing_field", 'item yielded, but "price" is empty'),
        # 12
        ("/good", "worked", "everything worked. parse_product yielded 1 item"),
        # Others
        ("/ignored", "ignored", "not downloaded: Forbidden by robots.txt"),
        ("/inline", "worked", "downloaded, with status 200"),
    ],
)
def test_the_answer(why: Why, path: str, answer: str, expected: str) -> None:
    code, output = why(path)
    json_code, json_output = why(path, "--json")

    assert expected in output
    assert json.loads(json_output)["answer"] == answer
    exit_codes = {"worked": 0, "never_seen": 2}
    assert code == json_code == exit_codes.get(answer, 1)


def test_a_request_that_was_not_downloaded_before_the_end(
    crawl: Crawl, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class ImpatientSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(20):
                yield Request(self.site.url(f"/{number}"), priority=-number)

    settings = {"CLOSESPIDER_PAGECOUNT": 1, "CONCURRENT_REQUESTS": 1}
    crawl(ImpatientSpider, recorder_settings(tmp_path) | settings)

    assert execute(tmp_path, "why", "site", site.url("/19")) == 1
    expected = "not downloaded before the run ended (closespider_pagecount)"
    assert expected in capsys.readouterr().out


def test_the_whole_output(why: Why) -> None:
    _, output = why("/no-price")
    url, result, _, listing, page, _, item, missing, name, price, *_ = (
        output.splitlines()
    )

    assert url.endswith("/no-price")
    assert result == 'Result: item yielded, but "price" is empty'
    assert listing.split()[:4] == ["start", "/listing", "200", "parse_listing"]
    assert listing.endswith("requests")
    assert page.split() == [
        *("callback", "/no-price", "200", "parse_product", "1", "item")
    ]
    assert item == "Item 1 (dict): scraped"
    assert missing == "  missing: price"
    assert (name, price) == ("  name = no-price", "  price = (empty)")
    assert "Body: saved" in output
    # Text from a website must not control the terminal.
    assert "\x1b" not in output


def test_a_traceback_is_shown(why: Why) -> None:
    _, output = why("/crash")

    assert "Error in the callback:" in output
    assert "in parse_product" in output
    assert "raised an error" in output
    # Only the lines of the spider matter.
    assert "scraper.py" not in output
    assert output.count("  File ") == 1
    assert "ValueError: no price on this page\n" in output.partition("  File ")[2]


def test_a_failed_download_shows_no_traceback(why: Why) -> None:
    _, output = why(NOTHING_LISTENS_HERE)

    assert "Traceback" not in output
    assert output.partition("Attempts:")[2].count("RefusedError:") == 2


def test_a_retry_shows_every_attempt(why: Why) -> None:
    _, output = why("/flaky")

    lines = [line.split() for line in output.partition("Attempts:")[2].splitlines()]
    assert lines[1:3] == [["callback", "503"], ["retry", "200"]]
    assert "everything worked" in output


def test_a_redirect_is_followed(why: Why) -> None:
    _, output = why("/redirect")

    assert output.splitlines()[0].endswith("/product")
    assert "everything worked" in output
    assert "/redirect" in output


def test_the_first_request_of_a_duplicate_is_named(why: Why) -> None:
    _, output = why("/twice?b=2&a=1")

    assert "Note: The first one: http" in output
    assert "/twice?a=1&b=2" in output


def test_an_error_of_an_errback_is_shown(why: Why) -> None:
    _, output = why("/missing?errback")

    # The status is why the errback ran, so it comes first.
    assert "the server answered 404" in output
    assert "Error in the errback:" in output
    assert "KeyError: 'status'" in output


def test_only_the_interesting_items_are_shown_first(why: Why) -> None:
    _, output = why("/many")

    items = [line for line in output.splitlines() if line.startswith("Item ")]
    assert items[0].startswith("Item 7 (dict): dropped")
    assert len(items) == 5
    assert "3 more items" in output


def test_an_inline_request_names_the_page_that_awaited_it(why: Why) -> None:
    _, output = why("/inline")

    assert "A callback awaited it, for http" in output
    assert "/inline-page" in output


@pytest.mark.parametrize("path", ["/query", "/query?b=2&token=other", "/query#top"])
def test_a_page_is_found_without_its_query_and_without_secrets(
    why: Why, path: str
) -> None:
    code, output = why(path)

    assert code == 0
    assert output.splitlines()[0].endswith("/query?b=2&token=[redacted]")


def test_several_matches_are_listed(why: Why, shop: tuple[Path, Site]) -> None:
    code, output = why("/both")
    header, first, second = output.splitlines()

    assert code == 2
    assert (
        header == "No request has exactly this URL. 2 differ only in their query. "
        "Choose one with --request:"
    )
    assert first.endswith("/both?n=1")
    request_id = second.split()[0]
    assert execute(shop[0], "why", "site", "--request", request_id) == 0
    assert execute(shop[0], "why", "site", "--request", "123") == 2


def test_the_key_of_a_page_comes_first(
    crawl: Crawl, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class GatewaySpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            meta = {"blackbox": {"key": "https://shop.example/p/1"}}
            yield Request(self.site.url("/gateway"), meta=meta)

    crawl(GatewaySpider, recorder_settings(tmp_path))

    assert execute(tmp_path, "why", "site", "https://shop.example/p/1") == 0
    assert "/gateway" in capsys.readouterr().out


def test_a_page_that_is_missing_at_the_failures_level(
    crawl: Crawl, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = {"BLACKBOX_RECORD": "failures", "BLACKBOX_FIRST_N": 0}
    crawl(ProductSpider, recorder_settings(tmp_path) | settings)

    assert execute(tmp_path, "why", "site", site.url("/product")) == 2
    output = capsys.readouterr().out
    assert "It counted 1 good requests without saving them" in output
    assert "can have worked" in output


def test_another_run_can_be_chosen_and_is_suggested(
    crawl: Crawl, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class OtherPageSpider(ProductSpider):
        start_path = "/other"

    crawl(ProductSpider, recorder_settings(tmp_path))
    (older,) = recordings(tmp_path)
    older = older.rename(older.with_name("20200101-000000-aaaaaa.db"))
    crawl(OtherPageSpider, recorder_settings(tmp_path))
    url = site.url("/product")

    assert execute(tmp_path, "why", "site", url) == 2
    assert f"--run {older.stem}" in capsys.readouterr().out
    assert execute(tmp_path, "why", "site", url, "--run", "2020") == 0
    assert execute(tmp_path, "why", "site", url, "--run", "1999") == 2


Ask = Callable[..., dict[str, Any]]


@pytest.fixture
def ask(
    crawl: Crawl, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> Ask:
    """Record a crawl, and return the answer about one page as data."""

    def run(spider: type[Spider], path: str, **settings: Any) -> dict[str, Any]:
        if not recordings(tmp_path):
            crawl(spider, recorder_settings(tmp_path) | settings)
        capsys.readouterr()
        url = path if ":" in path else site.url(path)
        execute(tmp_path, "why", "site", url, "--json")
        answer: dict[str, Any] = json.loads(capsys.readouterr().out)
        return answer

    return run


def test_an_error_of_a_pipeline_is_not_blamed_on_the_callback(ask: Ask) -> None:
    class SlowSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            yield {"a": 1}
            await asyncio.sleep(0.2)
            raise ValueError("the real one")

    class FailingPipeline:
        def process_item(self, item: Any) -> Any:
            raise RuntimeError("the pipeline")

    answer = ask(SlowSpider, "/product", ITEM_PIPELINES={FailingPipeline: 1})

    assert answer["summary"] == "parse raised ValueError: the real one"


def test_an_error_of_a_spider_middleware(ask: Ask) -> None:
    class FailingMiddleware:
        def process_spider_input(self, response: Response) -> None:
            raise ValueError("a bug")

    answer = ask(ProductSpider, "/product", SPIDER_MIDDLEWARES={FailingMiddleware: 1})

    assert answer["answer"] == "middleware_error"
    assert answer["summary"] == "a middleware raised ValueError: a bug"


class Gateway:
    """Sends each request through another URL, as proxy services want it."""

    keeps_parent = True

    def process_request(self, request: Request) -> Request | None:
        if "gateway" in request.url:
            return None
        url = f"{request.url}?gateway"
        if self.keeps_parent:
            return request.replace(url=url)
        return Request(url, dont_filter=True)


class ForgetfulGateway(Gateway):
    keeps_parent = False


def test_a_request_that_a_downloader_middleware_replaced(ask: Ask) -> None:
    answer = ask(ProductSpider, "/product", DOWNLOADER_MIDDLEWARES={Gateway: 1})

    assert answer["answer"] == "worked"
    assert answer["request"]["url"].endswith("/product?gateway")


def test_a_replacement_without_a_parent_is_unknown(ask: Ask) -> None:
    settings = {"DOWNLOADER_MIDDLEWARES": {ForgetfulGateway: 1}}
    answer = ask(ProductSpider, "/product", **settings)

    assert answer["answer"] == "unknown"
    assert "A downloader middleware probably used" in answer["summary"]


class InlineSpider(SiteSpider):
    async def parse(self, response: Response) -> list[Any]:
        for path in ("/flaky", "/redirect", "/rejected"):
            with contextlib.suppress(IgnoreRequest):
                await Request(self.site.url(path))
        return [{"a": 1}]


class RejectResponse:
    def process_response(self, request: Request, response: Response) -> Response:
        if request.url.endswith("/rejected"):
            raise IgnoreRequest("not wanted")
        return response


def test_inline_requests_that_took_several_attempts_or_failed(ask: Ask) -> None:
    settings = {"DOWNLOADER_MIDDLEWARES": {RejectResponse: 1}}

    for path in ("/flaky", "/redirect"):
        answer = ask(InlineSpider, path, **settings)
        assert answer["summary"] == "downloaded, with status 200"
        assert "A callback awaited it" in answer["notes"][0]
    rejected = ask(InlineSpider, "/rejected", **settings)
    assert rejected["answer"] == "download_failed"
    assert "answered 200, but then a downloader middleware" in rejected["summary"]


def test_a_middleware_that_replaces_one_item_and_removes_another(ask: Ask) -> None:
    class TwoItemsSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"number": 1}
            yield {"number": 2}

    class ReplaceFirst:
        async def process_spider_output(
            self, response: Response, result: AsyncIterator[Any]
        ) -> AsyncIterator[Any]:
            async for item in result:
                if item["number"] == 1:
                    yield {"number": 100}

    answer = ask(TwoItemsSpider, "/product", SPIDER_MIDDLEWARES={ReplaceFirst: 500})

    assert answer["answer"] == "item_lost"
    expected = "a spider middleware removed 2 of 2 items, and made 1 new"
    assert answer["summary"] == expected


def test_an_attempt_whose_retry_was_not_saved_is_not_called_a_failure(
    ask: Ask, monkeypatch: pytest.MonkeyPatch
) -> None:
    class RetrySpider(SiteSpider):
        start_path = "/product"

    class FailOnce:
        def process_request(self, request: Request) -> None:
            if not request.meta.get("retry_times"):
                raise ConnectionError("temporary")

    original = Recorder._register

    def register(self: Recorder, *args: Any) -> Any:
        record = original(self, *args)
        if record.kind == "retry":
            self._limit_step = LimitStep.GOOD_REQUESTS
        return record

    monkeypatch.setattr(Recorder, "_register", register)
    settings = {
        "DOWNLOADER_MIDDLEWARES": {FailOnce: 900},
        "RETRY_EXCEPTIONS": [ConnectionError],
        "BLACKBOX_FIRST_N": 0,
    }

    class GoodSpider(RetrySpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}

    answer = ask(GoodSpider, "/product", **settings)

    assert answer["answer"] == "unknown"
    assert "It was probably tried again" in answer["summary"]
    assert any("became too large" in note for note in answer["notes"])


@pytest.mark.parametrize(
    "change",
    [
        "finished_at = NULL",
        "stats_json = '{\"blackbox/internal_errors\": 10}'",
        "stats_json = '{\"blackbox/rows_lost\": 1}'",
    ],
)
def test_the_state_of_a_request_in_an_incomplete_run_is_unknown(
    ask: Ask, tmp_path: Path, change: str
) -> None:
    class ImpatientSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(20):
                yield Request(self.site.url(f"/{number}"), priority=-number)

    settings = {"CLOSESPIDER_PAGECOUNT": 1, "CONCURRENT_REQUESTS": 1}
    assert ask(ImpatientSpider, "/19", **settings)["answer"] == "not_downloaded"
    (path,) = recordings(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute(f"UPDATE run SET {change}")

    answer = ask(ImpatientSpider, "/19")

    assert answer["answer"] == "unknown"
    assert "does not say what happened next" in answer["summary"]
    assert answer["notes"]


class UrlSpider(SiteSpider):
    paths = ("/%C3%BC?q=%C3%A9", "/frag#top", "/two?a=1#x", "/two?a=2", "")

    async def start(self) -> AsyncIterator[Any]:
        for path in self.paths:
            yield Request(self.site.url(path), dont_filter=True)

    def parse(self, response: Response) -> Iterator[Any]:
        yield {"a": 1}


@pytest.mark.parametrize(
    ("asked", "found"),
    [
        ("/ü?q=é", "/%C3%BC?q=%C3%A9"),
        ("/frag", "/frag#top"),
        ("/frag#other", "/frag#top"),
        ("/two?a=1", "/two?a=1#x"),
        ("/two?a=2#zz", "/two?a=2"),
        ("/", None),
        ("", None),
    ],
)
def test_a_url_can_be_written_in_several_ways(
    ask: Ask, site: Site, asked: str, found: str | None
) -> None:
    url = site.url(asked).replace("http://", "HTTP://")

    answer = ask(UrlSpider, url)

    assert answer["answer"] == "worked"
    if found is not None:
        assert answer["request"]["url"].endswith(found)


def test_another_page_is_never_shown_without_a_note(ask: Ask) -> None:
    class ItemSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/item?id=1"))
            yield Request(self.site.url("/item?id=2"), meta={"ignore": True})
            yield Request(self.site.url("/items?id=3"))
            yield Request(self.site.url("/only?id=1"))

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}

    settings = {"DOWNLOADER_MIDDLEWARES": {Ignore: 1}}
    only = ask(ItemSpider, "/only?id=999", **settings)
    several = ask(ItemSpider, "/item?id=999")

    assert only["request"]["url"].endswith("/only?id=1")
    assert "No request has exactly this URL" in only["notes"][0]
    # The one that was not downloaded is another page, so it is listed as well.
    assert [m["url"].rpartition("/")[2] for m in several["matches"]] == [
        "item?id=1",
        "item?id=2",
    ]


class LateSpider(SiteSpider):
    """Schedules a request by itself when it has nothing else to do."""

    is_late = False
    first: Request | None = None

    @classmethod
    def from_crawler(cls, crawler: Any, *args: Any, **kwargs: Any) -> Any:
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider.add_request, signals.spider_idle)
        return spider

    def parse(self, response: Response) -> Iterator[Any]:
        self.first = response.request
        yield {"a": 1}

    def add_request(self) -> None:
        if not self.is_late:
            self.is_late = True
            assert self.first is not None
            late = self.first.replace(url=self.site.url("/late"), callback=self.crash)
            self.crawler.engine.crawl(late)

    def crash(self, response: Response) -> None:
        raise ValueError("late crash")


def test_a_request_that_the_spider_scheduled_by_itself(ask: Ask) -> None:
    answer = ask(LateSpider, "/late")

    assert answer["answer"] == "callback_error"
    assert answer["summary"] == "crash raised ValueError: late crash"
    # The first page has a result of its own.
    assert ask(LateSpider, "/product")["request"]["url"].endswith("/product")


def test_a_download_of_a_component(ask: Ask) -> None:
    answer = ask(ProductSpider, "/robots.txt", ROBOTSTXT_OBEY=True)

    assert answer["summary"] == "downloaded, with status 200"


def test_a_request_that_a_spider_middleware_replaced(ask: Ask) -> None:
    class AddLanguage:
        async def process_spider_output(
            self, response: Response, result: AsyncIterator[Any]
        ) -> AsyncIterator[Any]:
            async for output in result:
                if isinstance(output, Request):
                    output = output.replace(url=f"{output.url}?lang=en")
                yield output

    class LinkSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}
            if response.url.endswith("/product"):
                yield Request(self.site.url("/next"))

    answer = ask(LinkSpider, "/next", SPIDER_MIDDLEWARES={AddLanguage: 500})

    assert answer["answer"] == "worked"
    assert answer["request"]["url"].endswith("/next?lang=en")


def test_a_middleware_that_only_adds_an_item(ask: Ask) -> None:
    class AddItem:
        async def process_spider_output(
            self, response: Response, result: AsyncIterator[Any]
        ) -> AsyncIterator[Any]:
            async for output in result:
                yield output
            yield {"added": True}

    answer = ask(ProductSpider, "/product", SPIDER_MIDDLEWARES={AddItem: 500})

    assert answer["answer"] == "worked"
    assert len(answer["items"]) == 2


def test_an_errback_that_fails_after_an_error_of_a_middleware(ask: Ask) -> None:
    class RejectInput:
        def process_spider_input(self, response: Response) -> None:
            raise ValueError("rejected")

    class ErrbackSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), errback=self.on_error)

        def on_error(self, failure: Any) -> None:
            raise KeyError("a bug")

    answer = ask(ErrbackSpider, "/product", SPIDER_MIDDLEWARES={RejectInput: 500})

    assert answer["summary"] == "on_error raised KeyError: 'a bug'"


def test_a_callback_that_was_still_running_at_the_end(ask: Ask, tmp_path: Path) -> None:
    ask(ProductSpider, "/product")
    (path,) = recordings(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE items SET outcome = 'unfinished'")
    waiting = ask(ProductSpider, "/product")
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE pages SET is_finished = 0")
    running = ask(ProductSpider, "/product")

    assert waiting["answer"] == running["answer"] == "unfinished"
    assert "still in the pipelines" in waiting["summary"]
    assert "parse did not finish" in running["summary"]


def test_an_output_that_is_not_an_item(
    crawl: Crawl, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class TextSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield "text"

    crawl(TextSpider, recorder_settings(tmp_path))
    execute(tmp_path, "why", "site", site.url("/product"))

    expected = "Item 1 (str): scraped (not saved: it is not an item, but builtins:str)"
    assert expected in capsys.readouterr().out


def test_links_that_were_never_downloaded_do_not_hide_the_page(ask: Ask) -> None:
    class FooterSpider(SiteSpider):
        allowed_domains = ("127.0.0.1",)

        def parse(self, response: Response) -> Iterator[Any]:
            depth = response.meta["depth"]
            yield Request("http://elsewhere.example/")
            yield Request(self.site.url("/product"))
            yield Request(self.site.url(f"/{depth + 1}"))

    page = ask(FooterSpider, "/product", DEPTH_LIMIT=3)
    footer = ask(FooterSpider, "http://elsewhere.example/")

    assert page["answer"] == "worked"
    assert "requests for this page never got to the download" in page["notes"][0]
    assert footer["answer"] == "offsite"
    assert "never got to the download" in footer["notes"][0]


def test_many_matches_are_listed_as_data_too(ask: Ask) -> None:
    class ManySpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(25):
                yield Request(self.site.url(f"/many?n={number}"))

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}

    answer = ask(ManySpider, "/many")

    assert answer["error"].startswith("No request has exactly this URL. 25 differ")
    assert answer["error"].endswith("... and 5 more")
    assert [m["url"].rpartition("=")[2] for m in answer["matches"]] == [
        str(number) for number in range(20)
    ]


def test_one_attempt_can_be_chosen(
    why: Why, shop: tuple[Path, Site], capsys: pytest.CaptureFixture[str]
) -> None:
    _, output = why("/flaky", "--json")
    first, last = json.loads(output)["attempts"]

    assert execute(shop[0], "why", "site", "--request", first["id"]) == 1
    output = capsys.readouterr().out
    assert f"the answer was 503. Request {last['id']} continued it" in output
    code, output = why("/flaky", "--request", first["id"])
    assert code == 2
    assert "Give either a URL, or a request" in output


def test_names_to_redact_from_the_spider_are_used(ask: Ask) -> None:
    class SidSpider(ProductSpider):
        start_path = "/product?sid=5&a=1"
        custom_settings = {"BLACKBOX_REDACT_PARAMS": ("sid",)}  # noqa: RUF012

    answer = ask(SidSpider, "/product?sid=other&a=1")

    assert answer["request"]["url"].endswith("?sid=[redacted]&a=1")


def test_a_duplicate_of_a_request_that_robots_txt_blocked(ask: Ask) -> None:
    class TwiceSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for path in ("/a?x=1&y=2", "/a?y=2&x=1"):
                yield Request(self.site.url(path), meta={"ignore": True})

    answer = ask(TwiceSpider, "/a?y=2&x=1", DOWNLOADER_MIDDLEWARES={Ignore: 1})

    assert answer["answer"] == "duplicate"
    assert "/a?x=1&y=2" in answer["notes"][0]


def test_changes_by_pipelines_are_shown(
    crawl: Crawl, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class SetPrice:
        def process_item(self, item: Any) -> Any:
            return item | {"price": 5}

    settings = {"ITEM_PIPELINES": {SetPrice: 1}}
    crawl(ProductSpider, recorder_settings(tmp_path) | settings)

    execute(tmp_path, "why", "site", site.url("/product"))

    output = capsys.readouterr().out
    assert "  price = 9.50 -> 5 after the pipelines\n" in output
    assert "  name = Relay\n" in output


def test_a_long_chain_is_shortened(
    crawl: Crawl, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class NextPageSpider(SiteSpider):
        start_path = "/0"

        def parse(self, response: Response) -> Iterator[Any]:
            number = int(response.url.rpartition("/")[2])
            yield {"a": 1}
            if number < 30:
                yield Request(self.site.url(f"/{number + 1}"))

    crawl(NextPageSpider, recorder_settings(tmp_path))

    execute(tmp_path, "why", "site", site.url("/30"))

    output = capsys.readouterr().out
    assert "... 18 more" in output
    assert "  /2 " in output
    assert "  /3 " not in output
    assert "  /21 " in output


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE items SET missing_json = NULL",
        "UPDATE items SET data_json = '{'",
        "UPDATE items SET data_json = '[1]'",
        "UPDATE pages SET body_state = 'odd'",
        "UPDATE pages SET body_state = NULL",
        "UPDATE requests SET tags_json = '{'",
        "UPDATE run SET settings_json = '[]'",
        "ALTER TABLE requests DROP COLUMN is_chain_cut",
    ],
)
@pytest.mark.parametrize("options", [(), ("--json",)])
def test_a_damaged_recording_is_reported(
    crawl: Crawl,
    site: Site,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    damage: str,
    options: tuple[str, ...],
) -> None:
    crawl(ProductSpider, recorder_settings(tmp_path))
    (path,) = recordings(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute(damage)

    code = execute(tmp_path, "why", "site", site.url("/product"), *options)

    output = capsys.readouterr().out
    # Without a part that this kind of output needs, there is no output at all.
    assert code in (0, 2)
    assert ("Cannot read the recording" in output) is (code == 2)
    if options:
        json.loads(output)


@pytest.mark.parametrize("command", ["why", "show"])
def test_the_output_can_end_early_and_lack_characters(
    crawl: Crawl, site: Site, tmp_path: Path, command: str
) -> None:
    class UnicodeSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"name": "日本 €", "many": "x" * 90}

    crawl(UnicodeSpider, recorder_settings(tmp_path))
    script = (
        "import sys; from pathlib import Path; from tests.commands import execute; "
        "sys.exit(execute(Path(sys.argv[1]), *sys.argv[2:]))"
    )
    arguments = [str(tmp_path), command, "site", site.url("/product")]
    environment = os.environ | {"PYTHONPATH": f"src{os.pathsep}."}

    complete = subprocess.run(
        [sys.executable, "-c", script, *arguments],
        env=environment | {"PYTHONIOENCODING": "ascii"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    closed = subprocess.Popen(
        [sys.executable, "-c", script, *arguments],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert closed.stdout is not None
    assert closed.stderr is not None
    closed.stdout.close()

    assert (complete.returncode, complete.stderr) == (0, "")
    assert closed.stderr.read() == b""
    closed.wait()


def test_the_chain_continues_in_the_run_before_a_pause(
    crawl: Crawl, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class PausedSpider(SiteSpider):
        is_first_run = True

        async def start(self) -> AsyncIterator[Any]:
            if self.is_first_run:
                yield Request(self.site.url("/start"))

        def parse(self, response: Response) -> Iterator[Any]:
            for number in range(9):
                yield Request(self.site.url(f"/{number}"), self.parse_end)

        def parse_end(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}

    settings = recorder_settings(tmp_path) | {
        "JOBDIR": str(tmp_path / "job"),
        "CONCURRENT_REQUESTS": 1,
        "CLOSESPIDER_PAGECOUNT": 1,
    }
    crawl(PausedSpider, settings)
    (first,) = recordings(tmp_path)
    first = first.rename(first.with_name("20200101-000000-aaaaaa.db"))
    PausedSpider.is_first_run = False
    crawl(PausedSpider, settings | {"CLOSESPIDER_PAGECOUNT": 0})
    (second,) = set(recordings(tmp_path)) - {first}
    (page, *_) = query(second, "SELECT url FROM pages")

    assert execute(tmp_path, "why", "site", page["url"]) == 0
    output = capsys.readouterr().out
    assert f"in run {first.stem}" in output
    assert "/start" in output


def test_show_prints_the_page_exactly(
    shop: tuple[Path, Site], capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    folder, site = shop

    assert execute(folder, "show", "site", site.url("/good")) == 0
    assert capfdbinary.readouterr().out == PRODUCT_PAGE.encode()


def test_show_opens_a_private_file(
    shop: tuple[Path, Site], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    folder, site = shop

    assert execute(folder, "show", "site", site.url("/good"), "--open") == 0
    (path,) = tmp_path.iterdir()
    assert opened == [path.as_uri()]
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("path", ["/too-deep", "/unknown"])
def test_show_without_a_page(why: Why, path: str) -> None:
    code, _ = why(path, command="show")

    assert code == 2


def test_show_says_why_a_body_is_missing(
    crawl: Crawl, site: Site, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    crawl(ProductSpider, recorder_settings(tmp_path) | {"BLACKBOX_MAX_BODY_KB": 0})

    assert execute(tmp_path, "show", "site", site.url("/product")) == 2
    assert "See BLACKBOX_MAX_BODY_KB" in capsys.readouterr().out
