"""Starts a replay."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from scrapy import Spider
from scrapy.crawler import AsyncCrawlerRunner
from scrapy.settings import Settings

from scrapy_blackbox.config import Config
from scrapy_blackbox.redact import is_redacted
from scrapy_blackbox.replay.network import blocked_connections
from scrapy_blackbox.replay.offline import OfflineAddon
from scrapy_blackbox.replay.session import SESSION_SETTING, PageResult, Session
from scrapy_blackbox.store.reader import load_pages, load_spider_args

# Later than any other add-on, so that replay has the last word on settings.
ADDON_ORDER = 1_000_000


async def replay(
    spider_class: type[Spider],
    recording: Path,
    settings: Settings | None = None,
    spider_args: Mapping[str, Any] | None = None,
) -> list[PageResult]:
    """Run the spider's current callbacks on every page of a recording.

    The spider gets the arguments of the recorded run, and ``spider_args`` replace
    them by name. The recording chooses which methods of the spider are called, and
    with which arguments, so only replay recordings that you trust.
    """
    saved_args = load_spider_args(recording)
    arguments = saved_args | dict(spider_args or {})
    hidden = [
        f"spider argument {name!r}: redacted"
        for name, value in saved_args.items()
        if arguments[name] is value and is_redacted(value)
    ]
    pages = [
        replace(page, losses=[*page.losses, *hidden]) for page in load_pages(recording)
    ]
    crawler = AsyncCrawlerRunner(settings).create_crawler(spider_class)
    config = Config.from_settings(crawler.settings)
    session = Session(pages, config.redactor(), frozenset(config.ignore_fields))
    overrides = {
        SESSION_SETTING: session,
        # Set before add-ons load, so that ours does not install the recorder.
        "BLACKBOX_ENABLED": False,
        "ADDONS": {**crawler.settings.getdict("ADDONS"), OfflineAddon: ADDON_ORDER},
    }
    crawler.settings.setdict(overrides, "cmdline")
    with blocked_connections(session.connection_blocked):
        await crawler.crawl_async(**arguments)
    return session.finish()
