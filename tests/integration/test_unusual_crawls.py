"""Recordings of crawls that do something less common."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from scrapy import Request, Spider
from scrapy.crawler import Crawler
from scrapy.exceptions import CloseSpider, IgnoreRequest
from scrapy.http import HtmlResponse, Response
from scrapy.linkextractors import LinkExtractor
from scrapy.spiders import CrawlSpider, Rule

from scrapy_blackbox.error_text import MAX_ERROR_LENGTH
from scrapy_blackbox.recorder import Recorder
from scrapy_blackbox.records import MAX_PARENTS
from tests import crawling
from tests.conftest import Crawl
from tests.crawling import CrawlThread, SiteSpider, offline, run_crawl
from tests.integration.conftest import recorder_settings, recordings
from tests.integration.spiders import ProductSpider
from tests.recordings import query
from tests.server import Site

ALL = "SELECT * FROM {} ORDER BY rowid"


@pytest.fixture
def record(crawl: Crawl, tmp_path: Path) -> Any:
    """Crawl, and return the path of the recording."""

    def run(spider: type[Spider], **settings: Any) -> Path:
        before = set(recordings(tmp_path))
        crawl(spider, recorder_settings(tmp_path) | settings)
        (path,) = set(recordings(tmp_path)) - before
        return path

    return run


def names(rows: list[dict[str, Any]]) -> list[str]:
    return [row["url"].rpartition("/")[2] for row in rows]


def test_a_resumed_crawl_is_recorded_like_any_other(
    record: Any, tmp_path: Path
) -> None:
    class ResumedSpider(SiteSpider):
        is_first_run = True

        async def start(self) -> AsyncIterator[Any]:
            if self.is_first_run:
                for number in range(6):
                    url = self.site.url(f"/{number}")
                    yield Request(url, priority=-number, cb_kwargs={"n": number})

        def parse(self, response: Response, n: int) -> Iterator[Any]:
            if self.is_first_run:
                raise CloseSpider("pause")
            if n == 5:
                raise ValueError("a bug")
            yield {"number": n}

    settings = {"JOBDIR": str(tmp_path / "job"), "CONCURRENT_REQUESTS": 1}
    record(ResumedSpider, **settings)
    ResumedSpider.is_first_run = False
    path = record(ResumedSpider, **settings)
    pages = query(path, ALL.format("pages"))
    items = query(path, ALL.format("items"))

    # The first run can finish a page or two that were already on their way.
    assert names(pages)[-3:] == ["3", "4", "5"]
    reasons = [json.loads(page["reasons_json"]) for page in pages]
    assert reasons == [[]] * (len(pages) - 1) + [["callback_error"]]
    assert all(page["input_callback"] == "_parse" for page in pages)
    assert [i["page_id"] for i in items] == [p["id"] for p in pages[:-1]]
    assert {r["kind"] for r in query(path, ALL.format("requests"))} == {"start"}


def test_the_same_request_object_can_be_yielded_again(record: Any) -> None:
    class AgainSpider(SiteSpider):
        visits = 0

        def parse(self, response: Response) -> Iterator[Any]:
            self.visits += 1
            yield {"visit": self.visits}
            if self.visits < 4:
                assert response.request
                response.request.dont_filter = True
                yield response.request

    path = record(AgainSpider)
    requests = query(path, ALL.format("requests"))
    pages = query(path, ALL.format("pages"))

    ids = [row["id"] for row in requests]
    assert len(set(ids)) == 4
    assert [row["parent_id"] for row in requests] == [None, *ids[:3]]
    assert [page["request_id"] for page in pages] == ids
    assert [page["n_items"] for page in pages] == [1] * 4


def test_the_same_request_object_can_be_scheduled_twice_at_once(record: Any) -> None:
    class TwiceSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            request = Request(self.site.url("/product"))
            yield request
            yield request

    requests = query(record(TwiceSpider), ALL.format("requests"))

    assert sorted(row["state"] for row in requests) == ["done", "dropped"]


def test_a_redirect_loop_shows_its_cause(record: Any) -> None:
    class LoopSpider(SiteSpider):
        start_path = "/redirect"

        async def start(self) -> AsyncIterator[Any]:
            url = self.site.url("/redirect")
            yield Request(url, meta={"redirect_ttl": 0}, errback=self.on_error)

        async def on_error(self, failure: Any) -> list[Any]:
            assert failure.request.errback == self.on_error
            await Request(self.site.url("/inline"))
            return [{"from": "errback"}]

    path = record(LoopSpider)
    failed, inline = query(path, ALL.format("requests"))
    (item,) = query(path, ALL.format("items"))

    assert failed["state"] == "failed"
    assert failed["error_type"] == "IgnoreRequest"
    assert "redirections" in failed["error_text"]
    assert (inline["kind"], inline["parent_id"]) == ("inline", failed["id"])
    assert item["request_id"] == failed["id"]


@pytest.mark.parametrize("error", [ValueError("no body"), IgnoreRequest("no body")])
def test_an_error_of_a_downloader_middleware(record: Any, error: Exception) -> None:
    class FailingMiddleware:
        def process_response(self, request: Request, response: Response) -> Response:
            raise error

    path = record(ProductSpider, DOWNLOADER_MIDDLEWARES={FailingMiddleware: 500})
    (request,) = query(path, ALL.format("requests"))

    assert request["state"] == "failed"
    assert request["error_text"] == "no body"
    assert request["errback"] is None


class StoresRequests:
    """Turns requests into dicts, as code that saves them does."""

    errbacks: ClassVar[list[Any]] = []

    @classmethod
    def from_crawler(cls, crawler: Any) -> Any:
        middleware = cls()
        middleware.crawler = crawler  # type: ignore[attr-defined]
        return middleware

    def process_request(self, request: Request) -> None:
        self.errbacks.append(request.errback)
        request.to_dict(spider=self.crawler.spider)  # type: ignore[attr-defined]

    def process_response(self, request: Request, response: Response) -> Response:
        self.process_request(request)
        return response


class FetchesTokenFirst:
    async def process_request(self, request: Request) -> None:
        if "/token" not in request.url:
            url = f"{request.url}/token"
            await request.replace(url=url, callback=None, dont_filter=True)


@pytest.mark.parametrize("middleware", [StoresRequests, FetchesTokenFirst])
def test_middlewares_see_the_requests_of_the_spider_unchanged(
    crawl: Crawl, tmp_path: Path, middleware: type
) -> None:
    StoresRequests.errbacks.clear()
    settings = {"DOWNLOADER_MIDDLEWARES": {middleware: 500}}

    result = crawl(ProductSpider, recorder_settings(tmp_path) | settings)

    assert len(result.items()) == 1
    assert set(StoresRequests.errbacks) <= {None}


@pytest.mark.parametrize("level", ["full", "failures"])
def test_a_middleware_that_returns_the_same_request_to_retry_it(
    record: Any, level: str
) -> None:
    class RetryTwice:
        def process_response(
            self, request: Request, response: Response
        ) -> Response | Request:
            request.meta["tries"] = request.meta.get("tries", 0) + 1
            if request.meta["tries"] == 3:
                return response
            request.dont_filter = True
            return request

    settings = {"DOWNLOADER_MIDDLEWARES": {RetryTwice: 500}, "BLACKBOX_FIRST_N": 0}
    path = record(ProductSpider, BLACKBOX_RECORD=level, **settings)
    requests = query(path, ALL.format("requests"))

    if level == "failures":
        assert requests == []
        return
    assert [(r["kind"], r["attempt"], r["state"]) for r in requests] == [
        ("start", 1, "done"),
        ("retry", 2, "done"),
        ("retry", 3, "done"),
    ]
    assert [r["parent_id"] for r in requests] == [
        None,
        *(r["id"] for r in requests[:2]),
    ]


def without_private_attribute(self: Recorder, request: Request) -> bool:
    """Run the real method with a downloader that lacks the attribute."""
    engine = SimpleNamespace(downloader=SimpleNamespace())
    recorder: Any = SimpleNamespace(_crawler=SimpleNamespace(engine=engine))
    return ORIGINAL_IS_UNSCHEDULED(recorder, request)


ORIGINAL_IS_UNSCHEDULED = Recorder._is_unscheduled


def test_a_scrapy_version_without_its_private_parts(
    record: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*args: Any) -> None:
        raise AttributeError("not in this version")

    monkeypatch.setattr(Recorder, "_watch_failures", missing)
    monkeypatch.setattr(Crawler, "get_downloader_middleware", missing)
    monkeypatch.setattr(Recorder, "_is_unscheduled", without_private_attribute)

    class PartlyFailingSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/page"))
            yield Request("http://127.0.0.1:1/", errback=self.on_error)

        async def parse(self, response: Response) -> None:
            await Request(self.site.url("/inline"))

        def on_error(self, failure: Any) -> None:
            pass

    path = record(PartlyFailingSpider, RETRY_ENABLED=False)
    requests = {r["url"]: r for r in query(path, ALL.format("requests"))}
    kinds = {names([r])[0]: (r["kind"], r["state"]) for r in requests.values()}

    assert kinds == {
        "page": ("start", "done"),
        "inline": ("inline", "done"),
        "": ("start", "failed"),
    }


def test_no_body_is_lost_when_the_writer_can_keep_up(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The recorded signals keep every response, and then Scrapy pauses.
    monkeypatch.setattr(crawling, "RECORDED_SIGNALS", ())
    body = b"<p>" + os.urandom(75_000).hex().encode()

    class PacedSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(100):
                yield Request(self.site.url(f"/{number}"))
                await asyncio.sleep(0.01)

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}

    def serve(request: Request) -> Response:
        # Different bodies, because equal ones are saved once.
        return HtmlResponse(request.url, body=body + request.url.encode())

    # The bodies of the whole crawl are four times as large.
    settings = {"BLACKBOX_BODY": "all", "BLACKBOX_BUFFER_MB": 4} | offline(serve)
    result = crawl(PacedSpider, recorder_settings(tmp_path) | settings)

    assert result.stats["blackbox/bodies_saved"] == 100


def test_the_text_of_errors_is_cleaned_before_it_is_cut(record: Any) -> None:
    url = "https://user:secret-value@a.example/"
    lengths = range(MAX_ERROR_LENGTH - 100, MAX_ERROR_LENGTH + 100, 5)

    class LongErrorSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for length in lengths:
                yield Request(self.site.url(f"/{length}"), cb_kwargs={"n": length})

        def parse(self, response: Response, n: int) -> None:
            raise ValueError("a" * n + url + "z" * n)

    errors = query(record(LongErrorSpider), ALL.format("errors"))

    assert len(errors) == len(lengths)
    assert all("secret" not in e["message"] + e["traceback"] for e in errors)


@pytest.mark.parametrize("separator", [" ", ""])
@pytest.mark.parametrize("shift", [0, 1000, 2000])
def test_a_very_long_error_with_many_secrets(
    record: Any, separator: str, shift: int
) -> None:
    class LongErrorSpider(SiteSpider):
        def parse(self, response: Response) -> None:
            url = f"https://u:{'SECRET' * 100}@h.example/?token={'SECRET' * 500}"
            raise ValueError("a" * shift + separator.join([url] * 80))

    (error,) = query(record(LongErrorSpider), ALL.format("errors"))

    assert "SECRETSECRET" not in error["message"] + error["traceback"]
    assert "[redacted]" in error["message"]


def test_requests_that_a_stop_cancels_are_no_failures(record: Any) -> None:
    class StoppingSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(8):
                yield Request(self.site.url(f"/slow-{number}"))
            await asyncio.sleep(0.2)
            stop = self.crawler.engine.stop_async(mode="fast")
            self.stopping = asyncio.ensure_future(stop)

    path = record(StoppingSpider)
    requests = query(path, ALL.format("requests"))

    assert len(requests) == 8
    assert {row["state"] for row in requests} == {"downloading"}


def test_depth_priority_and_options_set_by_spider_middlewares(record: Any) -> None:
    class HideSecond:
        async def process_spider_output(
            self, response: Response, result: AsyncIterator[Any]
        ) -> AsyncIterator[Any]:
            async for request in result:
                if request.url.endswith("/2"):
                    request.meta["blackbox"] = False
                yield request

    class DeepSpider(SiteSpider):
        start_path = "/0"

        def parse(self, response: Response) -> Iterator[Any]:
            number = int(response.url.rpartition("/")[2])
            if number < 2:
                yield Request(self.site.url(f"/{number + 1}"))

    settings = {"SPIDER_MIDDLEWARES": {HideSecond: 10}, "DEPTH_PRIORITY": 1}
    requests = query(record(DeepSpider, **settings), ALL.format("requests"))

    assert [(names([r])[0], r["depth"], r["priority"]) for r in requests] == [
        ("0", 0, 0),
        ("1", 1, -1),
    ]


@pytest.mark.parametrize(
    ("outer", "inline", "saved"),
    [
        (None, None, ["page", "inline"]),
        (None, False, ["page"]),
        (None, {"redact": 5}, ["page"]),
        (False, True, ["inline"]),
    ],
)
def test_an_inline_request_keeps_its_own_level(
    record: Any, outer: Any, inline: Any, saved: list[str]
) -> None:
    def meta(mark: Any) -> dict[str, Any]:
        return {} if mark is None else {"blackbox": mark}

    class InlineSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/page"), meta=meta(outer))

        async def parse(self, response: Response) -> None:
            await Request(self.site.url("/inline"), meta=meta(inline))

    path = record(InlineSpider)

    for table in ("requests", "pages"):
        assert sorted(names(query(path, ALL.format(table)))) == sorted(saved)


def test_a_failed_download_saves_its_parents(record: Any) -> None:
    class LinkSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield Request("http://127.0.0.1:1/")

    settings = {"BLACKBOX_RECORD": "failures", "BLACKBOX_FIRST_N": 0}
    path = record(LinkSpider, RETRY_ENABLED=False, **settings)
    parent, child = query(path, "SELECT * FROM requests ORDER BY t_scheduled")

    assert child["state"] == "failed"
    assert child["parent_id"] == parent["id"]
    assert parent["state"] == "done"


def test_a_very_long_chain_is_cut_and_marked(record: Any) -> None:
    length = 2 * MAX_PARENTS + 50

    class NextPageSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/0"), cb_kwargs={"number": 0})

        def parse(self, response: Response, number: int) -> Iterator[Any]:
            if number == length:
                raise ValueError
            next_number = number + 1
            url = self.site.url(f"/{next_number}")
            yield Request(url, cb_kwargs={"number": next_number})

    settings = {"BLACKBOX_RECORD": "failures", "BLACKBOX_FIRST_N": 0, "DEPTH_LIMIT": 0}
    requests = query(record(NextPageSpider, **settings), ALL.format("requests"))
    numbers = sorted(int(name) for name in names(requests))

    assert MAX_PARENTS < len(numbers) <= 2 * MAX_PARENTS + 1
    assert numbers == list(range(numbers[0], length + 1))
    assert [names([r])[0] for r in requests if r["is_chain_cut"]] == [str(numbers[0])]


def test_the_rules_of_a_crawl_spider_have_their_own_callbacks(record: Any) -> None:
    class RulesSpider(CrawlSpider):
        name = "rules"
        site: Site
        rules = (
            Rule(LinkExtractor(allow="/named"), callback="parse_named"),
            Rule(LinkExtractor(allow="/followed")),
        )

        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"))

        def parse_named(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}

    page = '<a href="/named">a</a><a href="/followed">b</a>'

    def serve(request: Request) -> Response:
        return HtmlResponse(request.url, body=page, encoding="utf-8", request=request)

    path = record(RulesSpider, **offline(serve))
    callbacks = {
        names([row])[0]: row["callback"] for row in query(path, ALL.format("requests"))
    }
    (counts,) = query(path, ALL.format("field_stats"))

    assert callbacks == {
        "product": "_parse",
        "named": "parse_named",
        "followed": "_callback",
    }
    assert counts["callback"] == "parse_named"
    # A replay needs the one that Scrapy calls.
    inputs = [row["input_callback"] for row in query(path, ALL.format("pages"))]
    assert sorted(set(inputs)) == ["_callback", "_parse"]


def test_close_spider_is_not_a_failure(record: Any) -> None:
    class ClosingSpider(SiteSpider):
        def parse(self, response: Response) -> None:
            raise CloseSpider("done")

    path = record(ClosingSpider)
    (page,) = query(path, ALL.format("pages"))

    assert page["reasons_json"] == "[]"
    assert query(path, ALL.format("errors")) == []


class FailOnOutput:
    async def process_spider_output(
        self, response: Response, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        async for output in result:
            yield output
            raise ValueError("a bug in a middleware")


class FailOnInput:
    def process_spider_input(self, response: Response) -> None:
        raise ValueError("a bug in a middleware")


@pytest.mark.parametrize("middleware", [FailOnOutput, FailOnInput])
def test_an_error_of_a_spider_middleware_is_not_blamed_on_the_callback(
    record: Any, middleware: type
) -> None:
    path = record(ProductSpider, SPIDER_MIDDLEWARES={middleware: 500})
    (page,) = query(path, ALL.format("pages"))
    (error,) = query(path, ALL.format("errors"))

    assert json.loads(page["reasons_json"]) == ["middleware_error"]
    assert error["stage"] == "middleware"


def test_an_error_without_readable_text(record: Any) -> None:
    class SilentError(Exception):
        def __str__(self) -> str:
            raise RuntimeError

    class SilentSpider(SiteSpider):
        def parse(self, response: Response) -> None:
            raise SilentError

    path = record(SilentSpider)

    (page,) = query(path, ALL.format("pages"))
    (error,) = query(path, ALL.format("errors"))
    assert json.loads(page["reasons_json"]) == ["callback_error"]
    assert error["type"] == "SilentError"


def test_an_exception_object_that_is_raised_again(record: Any) -> None:
    error = ValueError("the same object")

    class RepeatingSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(3):
                yield Request(self.site.url(f"/{number}"))

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}
            raise error

    path = record(RepeatingSpider)
    pages = query(path, ALL.format("pages"))

    assert [json.loads(p["reasons_json"]) for p in pages] == [["callback_error"]] * 3
    assert all(page["is_finished"] for page in pages)
    assert len(query(path, ALL.format("errors"))) == 3


def test_a_download_of_a_pipeline_is_not_an_inline_request(record: Any) -> None:
    class DownloadPipeline:
        @classmethod
        def from_crawler(cls, crawler: Any) -> Any:
            pipeline = cls()
            pipeline.crawler = crawler  # type: ignore[attr-defined]
            return pipeline

        async def process_item(self, item: Any) -> Any:
            await Request(item["image"])
            return item

    class ImageSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            for number in range(20):
                yield {"image": self.site.url(f"/image-{number}")}

    path = record(ImageSpider, ITEM_PIPELINES={DownloadPipeline: 1})
    images = query(path, "SELECT * FROM requests WHERE url LIKE '%image%'")

    assert len(images) == 20
    assert {(row["kind"], row["parent_id"]) for row in images} == {("other", None)}


def test_two_spiders_do_not_mix(
    crawl_thread: CrawlThread, site: Site, tmp_path: Path
) -> None:
    class First(ProductSpider):
        name = "first"

    class Second(ProductSpider):
        name = "second"

    async def crawl_both() -> None:
        settings = recorder_settings(tmp_path)
        await asyncio.gather(
            run_crawl(First, settings, {"site": site}),
            run_crawl(Second, settings, {"site": site}),
        )

    crawl_thread.run(crawl_both())

    for path in recordings(tmp_path):
        (run,) = query(path, ALL.format("run"))
        assert run["spider"] == path.parent.name
        assert len(query(path, ALL.format("pages"))) == 1
