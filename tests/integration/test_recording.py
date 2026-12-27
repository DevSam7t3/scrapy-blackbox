"""What the recorder saves, and that it never disturbs the crawl."""

from __future__ import annotations

import gc
import weakref
from collections.abc import AsyncIterator, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request, Spider
from scrapy.http import Response

from scrapy_blackbox.store import PageWriter, load_pages
from tests.conftest import Crawl
from tests.crawling import SiteSpider
from tests.integration.conftest import Record, recorder_settings, recordings
from tests.integration.spiders import ProductSpider
from tests.server import SECRET_COOKIE


def test_secrets_in_headers_and_meta_are_not_saved(record: Record) -> None:
    class SecretSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(
                self.site.url("/product"),
                headers={"Authorization": "secret-header-value"},
                meta={"token": "secret-meta-value"},
            )

    content = record(SecretSpider).read_bytes()

    for secret in (SECRET_COOKIE, "secret-header-value", "secret-meta-value"):
        assert secret.encode() not in content


def test_nothing_is_recorded_unless_enabled(crawl: Crawl, tmp_path: Path) -> None:
    settings = recorder_settings(tmp_path) | {"BLACKBOX_ENABLED": False}

    assert crawl(ProductSpider, settings).items()
    assert recordings(tmp_path) == []


class UnsavableItemSpider(SiteSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        yield {"value": object()}


class FailingCallbackSpider(SiteSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        yield {"value": 1}
        raise ValueError


class NestedFunctionCallbackSpider(SiteSpider):
    async def start(self) -> AsyncIterator[Any]:
        def parse_nested(response: Response) -> Iterator[Any]:
            yield {"value": 1}

        yield Request(self.site.url("/product"), callback=parse_nested)


@pytest.mark.parametrize(
    "spider", [UnsavableItemSpider, FailingCallbackSpider, NestedFunctionCallbackSpider]
)
def test_a_page_that_cannot_be_recorded_is_counted_and_the_crawl_goes_on(
    crawl: Crawl, tmp_path: Path, spider: type[Spider]
) -> None:
    result = crawl(spider, recorder_settings(tmp_path))

    assert len(result.items()) == 1
    assert result.stats["blackbox/pages_skipped"] == 1
    assert "blackbox/pages_recorded" not in result.stats


def test_a_folder_that_cannot_be_written_does_not_stop_the_crawl(
    crawl: Crawl, tmp_path: Path
) -> None:
    blocker = tmp_path / "file"
    blocker.touch()

    result = crawl(ProductSpider, recorder_settings(blocker / "folder"))

    assert result.items() == [{"name": "Relay", "price": "9.50"}]
    assert result.stats["blackbox/pages_skipped"] == 1


def test_an_error_while_saving_does_not_reach_the_crawl(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(PageWriter, "add", fail)

    result = crawl(ProductSpider, recorder_settings(tmp_path))

    assert result.items() == [{"name": "Relay", "price": "9.50"}]
    assert result.stats["blackbox/pages_skipped"] == 1


class StopsEarly:
    async def process_spider_output(
        self, response: Response, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        async for output in result:
            yield output
            return


class FailsEarly:
    async def process_spider_output(
        self, response: Response, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        async for output in result:
            yield output
            raise ValueError("another middleware failed")


@pytest.mark.parametrize("middleware", [StopsEarly, FailsEarly])
def test_a_page_that_another_middleware_cuts_short_is_counted(
    crawl: Crawl, tmp_path: Path, middleware: type
) -> None:
    class TwoItemsSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"number": 1}
            yield {"number": 2}

    settings = recorder_settings(tmp_path) | {"SPIDER_MIDDLEWARES": {middleware: 900}}
    result = crawl(TwoItemsSpider, settings)

    assert len(result.items()) == 1
    assert result.stats["blackbox/pages_skipped"] == 1


def test_errback_output_is_not_saved_as_callback_output(
    crawl: Crawl, tmp_path: Path
) -> None:
    class RejectResponse:
        def process_spider_input(self, response: Response) -> None:
            raise ValueError("rejected")

    class ErrbackSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), errback=self.on_error)

        def on_error(self, failure: Any) -> Iterator[Any]:
            yield {"from": "errback"}

    # Closer to the spider than Scrapy's own middlewares.
    middlewares = {"SPIDER_MIDDLEWARES": {RejectResponse: 1200}}
    result = crawl(ErrbackSpider, recorder_settings(tmp_path) | middlewares)
    (path,) = recordings(tmp_path)

    assert result.items() == [{"from": "errback"}]
    assert load_pages(path) == []


def test_none_is_ignored_and_arguments_are_saved_before_they_change(
    record: Record,
) -> None:
    class ChangingSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), cb_kwargs={"tags": []})

        def parse(self, response: Response, tags: list[str]) -> Iterator[Any]:
            tags.append("changed")
            yield None
            yield {"tags": tags}

    (page,) = load_pages(record(ChangingSpider))

    assert page.cb_kwargs == {"tags": []}
    assert page.items == [{"tags": ["changed"]}]


def test_a_page_that_cannot_be_saved_does_not_stay_in_memory(
    crawl: Crawl, tmp_path: Path
) -> None:
    """Scrapy pauses the crawl when too many responses are still in memory."""
    responses: list[weakref.ref[Response]] = []

    class DateSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            responses.append(weakref.ref(response))
            yield {"date": date(2026, 12, 27)}

    gc.disable()
    try:
        result = crawl(DateSpider, recorder_settings(tmp_path))
        # The test harness keeps every signal, and with it the response.
        result.events.clear()
        alive = [response for response in responses if response() is not None]
    finally:
        gc.enable()

    assert len(responses) == 1
    assert alive == []


def test_inputs_that_are_not_saved_are_named(record: Record) -> None:
    class PostSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(
                self.site.url("/product"),
                method="POST",
                meta={"cookiejar": 1, "_item": {}, "dont_retry": True},
            )

        def parse(self, response: Response) -> None:
            pass

    (page,) = load_pages(record(PostSpider))

    assert page.unsaved_inputs == [
        "meta['_item']",
        "meta['cookiejar']",
        "request method and body",
    ]
