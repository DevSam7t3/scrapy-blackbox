"""Sends the finished recording to another place, with Scrapy's feed storages."""

from __future__ import annotations

import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

from scrapy import Spider
from scrapy.crawler import Crawler
from scrapy.exceptions import NotConfigured
from scrapy.utils.asyncio import run_in_thread
from scrapy.utils.defer import ensure_awaitable
from scrapy.utils.misc import build_from_crawler, load_object

from scrapy_blackbox.error_text import error_message
from scrapy_blackbox.redact import Redactor
from scrapy_blackbox.store.runs import folder_name

logger = logging.getLogger(__name__)

# A run has a name of its own, so replacing a file is only possible if the URI has no
# placeholder.
FEED_OPTIONS = {"overwrite": True}


class Uploader:
    """Knows where the recording of one run goes.

    Creating it checks everything that can be checked without a connection.
    """

    def __init__(
        self, crawler: Crawler, uri: str, run_id: str, redactor: Redactor
    ) -> None:
        assert crawler.spider is not None
        self._spider: Spider = crawler.spider
        self._redactor = redactor
        self._uri = fill_in(uri, self._spider.name, run_id, datetime.now(UTC))
        # Logins are not logged.
        self.target = redactor.url(self._uri)
        self._storage = _create_storage(crawler, self._uri)

    async def upload(self, path: Path) -> None:
        file: IO[bytes] = await ensure_awaitable(self._storage.open(self._spider))
        try:
            await run_in_thread(_copy, path, file)
        except BaseException:
            file.close()
            raise
        await ensure_awaitable(self._storage.store(file))

    def describe(self, error: BaseException) -> str:
        """The text of an error, which can contain the address with its login."""
        text = f"{type(error).__name__}: {error_message(error, self._redactor)}"
        return text.replace(self._uri, self.target)


def fill_in(uri: str, spider: str, run_id: str, now: datetime) -> str:
    values = {
        "spider": folder_name(spider),
        "run_id": run_id,
        "time": f"{now:%Y-%m-%dT%H-%M-%S}",
    }
    for name, value in values.items():
        uri = uri.replace(f"%({name})s", value)
    return uri


def _create_storage(crawler: Crawler, uri: str) -> Any:
    scheme = urlsplit(uri).scheme
    storages = crawler.settings.getwithbase("FEED_STORAGES")
    if len(scheme) == 1:
        # A drive of Windows, such as C:\recordings.
        scheme = "file"
    storage = storages.get(scheme)
    if storage is None or scheme == "stdout":
        raise NotConfigured(f"recordings cannot be uploaded to {scheme!r}")
    return build_from_crawler(
        load_object(storage), crawler, uri, feed_options=dict(FEED_OPTIONS)
    )


def _copy(path: Path, target: IO[bytes]) -> None:
    with path.open("rb") as source:
        shutil.copyfileobj(source, target)
    target.flush()
