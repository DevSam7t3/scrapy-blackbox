"""Starts a replay, and makes sure that it ends."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from scrapy import Spider
from scrapy.crawler import AsyncCrawlerRunner, Crawler
from scrapy.settings import Settings

from scrapy_blackbox.config import Config
from scrapy_blackbox.redact import is_redacted
from scrapy_blackbox.replay.network import block_connections
from scrapy_blackbox.replay.offline import OfflineAddon
from scrapy_blackbox.replay.session import SESSION_SETTING, PageResult, Session
from scrapy_blackbox.store.reader import load_pages, load_spider_args

logger = logging.getLogger(__name__)

# Later than any other add-on, so that replay has the last word on settings.
ADDON_ORDER = 1_000_000

# How long a replay may take to stop before nobody waits for it any more.
STOP_SECONDS = 5


async def replay(
    spider_class: type[Spider],
    recording: Path,
    settings: Settings | None = None,
    spider_args: Mapping[str, Any] | None = None,
    *,
    patience: float = 60,
) -> list[PageResult]:
    """Run the spider's current callbacks on every page of a recording.

    The spider gets the arguments of the recorded run, and ``spider_args`` replace
    them by name. The replay gives up if nothing happens for ``patience`` seconds.

    The recording chooses which methods of the spider are called, and with which
    arguments, so only replay recordings that you trust.
    """
    saved_args = load_spider_args(recording)
    if saved_args is None and not spider_args:
        logger.warning(
            "The recorded crawl was started by a script, so its spider arguments "
            "are not known. If it had any, pass them to the replay."
        )
    arguments = {**(saved_args or {}), **(spider_args or {})}
    hidden = [
        f"spider argument {name!r}: redacted"
        for name, value in (saved_args or {}).items()
        if arguments[name] is value and is_redacted(value)
    ]
    pages = [
        replace(page, losses=[*page.losses, *hidden]) for page in load_pages(recording)
    ]
    crawler = AsyncCrawlerRunner(settings).create_crawler(spider_class)
    config = Config.from_settings(crawler.settings)
    session = Session(pages, config.redactor(), config.ignore_fields)
    overrides = {
        SESSION_SETTING: session,
        # Set before add-ons load, so that ours does not install the recorder.
        "BLACKBOX_ENABLED": False,
        "ADDONS": {**crawler.settings.getdict("ADDONS"), OfflineAddon: ADDON_ORDER},
    }
    crawler.settings.setdict(overrides, "cmdline")

    release = block_connections(session.connection_blocked)
    crawl = asyncio.ensure_future(crawler.crawl_async(**arguments))
    # Not before the spider's code has really stopped.
    crawl.add_done_callback(lambda _: release())
    try:
        await _wait_for(crawl, session, patience)
    finally:
        if not crawl.done():
            await _stop(crawler)
    return session.finish()


async def _wait_for(
    crawl: asyncio.Future[None], session: Session, patience: float
) -> None:
    while not crawl.done():
        progress = session.progress
        await asyncio.wait([crawl], timeout=patience)
        if not crawl.done() and session.progress == progress:
            session.give_up(patience)
            return
    # Raises the error of the crawl, if there was one.
    await crawl


async def _stop(crawler: Crawler) -> None:
    stopping = asyncio.ensure_future(crawler.stop_async(mode="fast"))
    _, unfinished = await asyncio.wait([stopping], timeout=STOP_SECONDS)
    if unfinished:
        logger.warning(
            "A callback is still running. Connections stay blocked until it ends."
        )
