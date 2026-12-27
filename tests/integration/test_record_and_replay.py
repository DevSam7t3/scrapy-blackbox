"""Record a crawl of the local site, then replay it without the network."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from scrapy import Request, Spider
from scrapy.http import Response
from scrapy.settings import Settings

from scrapy_blackbox import Addon
from scrapy_blackbox.compare import Outcome
from scrapy_blackbox.replay import PageResult, replay
from tests.conftest import Crawl
from tests.crawling import CrawlResult, CrawlThread, SiteSpider
from tests.server import SECRET_COOKIE, Site

Record = Callable[[type[Spider]], Path]
Replay = Callable[..., list[PageResult]]


class ProductSpider(SiteSpider):
    price_selector: ClassVar[str] = ".price::text"

    def parse(self, response: Response) -> Iterator[Any]:
        yield {
            "name": response.css(".name::text").get(),
            "price": response.css(self.price_selector).get(),
        }


class BrokenProductSpider(ProductSpider):
    price_selector = ".price-old::text"


def recorder_settings(folder: Path) -> dict[str, Any]:
    return {
        "ADDONS": {Addon: 500},
        "BLACKBOX_ENABLED": True,
        "BLACKBOX_DIR": str(folder),
    }


def recordings(folder: Path) -> list[Path]:
    return list(folder.rglob("*.db"))


@pytest.fixture
def record(crawl: Crawl, tmp_path: Path) -> Record:
    def run(spider: type[Spider]) -> Path:
        crawl(spider, recorder_settings(tmp_path))
        (path,) = recordings(tmp_path)
        return path

    return run


@pytest.fixture
def replay_offline(crawl_thread: CrawlThread, site: Site) -> Replay:
    """Replay a recording, and check that the site received no request."""

    def run(
        spider: type[Spider], path: Path, settings: dict[str, Any] | None = None
    ) -> list[PageResult]:
        site.hits.clear()
        results = crawl_thread.run(
            replay(spider, path, Settings(settings), {"site": site})
        )
        assert not site.hits
        return results

    return run


def test_an_unchanged_spider_gives_the_same_items(
    record: Record, replay_offline: Replay
) -> None:
    (result,) = replay_offline(ProductSpider, record(ProductSpider))

    assert result.outcome is Outcome.SAME
    assert result.items == [{"name": "Relay", "price": "9.50"}]


def test_a_selector_that_stops_matching_is_broken(
    record: Record, replay_offline: Replay
) -> None:
    (result,) = replay_offline(BrokenProductSpider, record(ProductSpider))

    assert result.outcome is Outcome.BROKEN
    assert result.comparison.emptied_fields == ["price"]


def test_a_repaired_selector_is_fixed(record: Record, replay_offline: Replay) -> None:
    (result,) = replay_offline(ProductSpider, record(BrokenProductSpider))

    assert result.outcome is Outcome.FIXED
    assert result.comparison.filled_fields == ["price"]


def test_a_callback_that_now_fails_is_broken(
    record: Record, replay_offline: Replay
) -> None:
    class FailingSpider(ProductSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield from super().parse(response)
            raise ValueError("bad price")

    (result,) = replay_offline(FailingSpider, record(ProductSpider))

    assert result.outcome is Outcome.BROKEN
    assert result.error == "ValueError('bad price')"


def test_a_renamed_callback_cannot_be_replayed(
    record: Record, replay_offline: Replay
) -> None:
    class OldSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), callback=self.parse_old)

        def parse_old(self, response: Response) -> Iterator[Any]:
            yield from self.parse(response)

    (result,) = replay_offline(ProductSpider, record(OldSpider))

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error == "the spider has no method 'parse_old'"


def test_an_inline_request_cannot_be_replayed(
    record: Record, replay_offline: Replay
) -> None:
    class InlineSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            # Copied meta must not make replay serve the parent page again.
            inline = await Request(self.site.url("/inline"), meta=response.meta)
            yield {"url": inline.url}

    (result,) = replay_offline(InlineSpider, record(InlineSpider))

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert result.error
    assert "/inline> is not in the recording" in result.error


def test_start_pipelines_and_new_requests_do_not_run(
    record: Record, replay_offline: Replay
) -> None:
    calls: list[str] = []

    class Pipeline:
        def process_item(self, item: Any) -> Any:
            calls.append("pipeline")
            return item

    class FollowingSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            calls.append("start")
            yield Request(self.site.url("/product"))

        def parse(self, response: Response) -> Iterator[Any]:
            yield from super().parse(response)
            yield Request(self.site.url("/next"), callback=self.parse_next)

        def parse_next(self, response: Response) -> None:
            calls.append("next")

    path = record(FollowingSpider)
    calls.clear()
    results = replay_offline(FollowingSpider, path, {"ITEM_PIPELINES": {Pipeline: 1}})

    assert "/product" in results[0].page.url
    assert calls.count("start") == calls.count("pipeline") == 0
    assert {result.outcome for result in results} == {Outcome.SAME}


def test_repeated_offsite_and_rejected_pages_reach_their_callback(
    record: Record, replay_offline: Replay
) -> None:
    class RecordedSpider(ProductSpider):
        handle_httpstatus_list: ClassVar[list[int]] = [404]

        async def start(self) -> AsyncIterator[Any]:
            for number in range(2):
                yield Request(
                    self.site.url("/product"),
                    callback=self.parse_numbered,
                    cb_kwargs={"number": number},
                    dont_filter=True,
                )
            yield Request(self.site.url("/missing"))

        def parse_numbered(self, response: Response, number: int) -> Iterator[Any]:
            yield {"number": number}

    class StricterSpider(RecordedSpider):
        allowed_domains = ("elsewhere.example",)
        handle_httpstatus_list: ClassVar[list[int]] = []

    results = replay_offline(StricterSpider, record(RecordedSpider))

    assert len(results) == 3
    assert {result.outcome for result in results} == {Outcome.SAME}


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

    result: CrawlResult = crawl(ProductSpider, recorder_settings(blocker / "folder"))

    assert result.items() == [{"name": "Relay", "price": "9.50"}]
