from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from scrapy import Spider
from scrapy.settings import Settings

from scrapy_blackbox import Addon
from scrapy_blackbox.replay import PageResult, ReplayOptions, replay
from tests.conftest import Crawl
from tests.crawling import CrawlThread
from tests.server import Site

Record = Callable[[type[Spider]], Path]
Replay = Callable[..., list[PageResult]]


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
        options = ReplayOptions(spider_args={"site": site})
        report = crawl_thread.run(replay(spider, path, Settings(settings), options))
        assert not site.hits
        return report.pages

    return run
