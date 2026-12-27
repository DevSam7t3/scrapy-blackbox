from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, Protocol

import pytest
from scrapy import Spider

from tests.crawling import CrawlResult, CrawlThread
from tests.server import Site, running_site


class Crawl(Protocol):
    def __call__(
        self, spider: type[Spider], settings: Mapping[str, Any] | None = None
    ) -> CrawlResult: ...


@pytest.fixture
def site() -> Iterator[Site]:
    with running_site() as site:
        yield site


@pytest.fixture(scope="session")
def crawl_thread() -> Iterator[CrawlThread]:
    thread = CrawlThread()
    yield thread
    thread.stop()


@pytest.fixture
def crawl(crawl_thread: CrawlThread, site: Site) -> Crawl:
    """Crawl the local site with the given spider and settings."""

    def run(
        spider: type[Spider], settings: Mapping[str, Any] | None = None
    ) -> CrawlResult:
        return crawl_thread.crawl(spider, settings, site=site)

    return run
