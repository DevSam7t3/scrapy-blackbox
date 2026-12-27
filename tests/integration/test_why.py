"""Every answer of ``why`` and ``show``, from a real recorded crawl."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request
from scrapy.exceptions import DropItem, IgnoreRequest
from scrapy.http import Response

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
    assert header == "2 requests match. Choose one with --request:"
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


def test_show_opens_a_page_without_its_scripts(
    shop: tuple[Path, Site], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    folder, site = shop

    assert execute(folder, "show", "site", site.url("/good"), "--open") == 0
    (path,) = tmp_path.iterdir()
    text = path.read_text()
    assert opened == [path.as_uri()]
    assert path.stat().st_mode & 0o777 == 0o600
    assert 'sandbox=""' in text
    assert "default-src 'none'" in text
    # The page is inside an attribute, so it cannot end the frame.
    assert "<h1" not in text
    assert "&lt;h1" in text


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
