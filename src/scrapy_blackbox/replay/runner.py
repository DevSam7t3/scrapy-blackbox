"""Starts a replay, and makes sure that it ends."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from scrapy import Spider
from scrapy.crawler import AsyncCrawlerRunner, Crawler
from scrapy.settings import Settings

from scrapy_blackbox.config import Config
from scrapy_blackbox.redact import is_redacted
from scrapy_blackbox.replay.compare import FieldChoice
from scrapy_blackbox.replay.network import block_connections
from scrapy_blackbox.replay.offline import SPIDER_MIDDLEWARES_SETTING, OfflineAddon
from scrapy_blackbox.replay.report import ReplayReport
from scrapy_blackbox.replay.selectors import tracker
from scrapy_blackbox.replay.session import (
    SESSION_SETTING,
    Session,
    selectors_of_current_page,
)
from scrapy_blackbox.store.reader import (
    ALL_PAGES,
    PageChoice,
    load_pages,
    load_spider_args,
)

logger = logging.getLogger(__name__)

# Later than any other add-on, so that replay has the last word on settings.
ADDON_ORDER = 1_000_000

# How long a replay may take to stop before nobody waits for it any more.
STOP_SECONDS = 5


@dataclass(frozen=True, slots=True)
class ReplayOptions:
    """What to replay, and how."""

    pages: PageChoice = ALL_PAGES
    # Replace the arguments of the recorded run by name.
    spider_args: Mapping[str, Any] = field(default_factory=dict)
    # Compare only this field, and no requests.
    only_field: str | None = None
    # Without them, the callbacks run as if the project had none.
    use_spider_middlewares: bool = True
    track_selectors: bool = True
    # The replay gives up if nothing happens for so many seconds.
    patience: float = 60


DEFAULT_OPTIONS = ReplayOptions()


async def replay(
    spider_class: type[Spider],
    recording: Path,
    settings: Settings | None = None,
    options: ReplayOptions = DEFAULT_OPTIONS,
) -> ReplayReport:
    """Run the spider's current callbacks on the pages of a recording.

    The recording chooses which methods of the spider are called, and with which
    arguments, so only replay recordings that you trust.
    """
    saved_args = load_spider_args(recording)
    notes = []
    if saved_args is None and not options.spider_args:
        notes.append(
            "The recorded crawl was started by a script, so its spider arguments "
            "are not known. If it had any, pass them with -a."
        )
    arguments = {**(saved_args or {}), **options.spider_args}
    hidden = [
        f"spider argument {name!r}: redacted"
        for name, value in (saved_args or {}).items()
        if arguments[name] is value and is_redacted(value)
    ]
    pages = [
        replace(page, losses=[*page.losses, *hidden])
        for page in load_pages(recording, options.pages)
    ]
    crawler = AsyncCrawlerRunner(settings).create_crawler(spider_class)
    config = Config.from_settings(crawler.settings)
    fields = FieldChoice(frozenset(config.ignore_fields), options.only_field)
    session = Session(pages, config.redactor(), fields)
    overrides = {
        SESSION_SETTING: session,
        # Set before add-ons load, so that ours does not install the recorder.
        "BLACKBOX_ENABLED": False,
        SPIDER_MIDDLEWARES_SETTING: options.use_spider_middlewares,
        "ADDONS": {**crawler.settings.getdict("ADDONS"), OfflineAddon: ADDON_ORDER},
    }
    crawler.settings.setdict(overrides, "cmdline")

    release = block_connections(session.connection_blocked)
    if options.track_selectors:
        tracker.start(selectors_of_current_page)
    crawl = asyncio.ensure_future(crawler.crawl_async(**arguments))
    # Not before the spider's code has really stopped.
    crawl.add_done_callback(lambda _: release())
    if options.track_selectors:
        crawl.add_done_callback(lambda _: tracker.stop())
    try:
        await _wait_for(crawl, session, options.patience)
    finally:
        if not crawl.done():
            await _stop(crawler)
    return ReplayReport(session.finish(), list(session.blocked), notes)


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
