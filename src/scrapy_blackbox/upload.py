"""Sends the finished recording to another place, with Scrapy's feed storages."""

from __future__ import annotations

import os
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any
from urllib.parse import quote, unquote, urlsplit

from scrapy import Spider
from scrapy.crawler import Crawler
from scrapy.exceptions import NotConfigured
from scrapy.extensions.feedexport import FileFeedStorage, FTPFeedStorage
from scrapy.utils.asyncio import run_in_thread
from scrapy.utils.defer import ensure_awaitable
from scrapy.utils.misc import build_from_crawler, load_object

from scrapy_blackbox.error_text import error_message
from scrapy_blackbox.redact import REDACTED, Redactor
from scrapy_blackbox.store.export import export
from scrapy_blackbox.store.runs import folder_name

# Each run has a name of its own, so this only replaces a file if the URI has no
# placeholder.
FEED_OPTIONS = {"overwrite": True}

# A shorter text is probably no secret, and also part of other words.
MIN_SECRET_LENGTH = 3

# An FTP server that does not answer would otherwise stop the end of a crawl for ever.
# The setting UPLOAD_TIMEOUT wins.
FTP_TIMEOUT = 60


class Uploader:
    """Knows where the recording of one run goes."""

    def __init__(self, recording: Path, uri: str, spider: str, redactor: Redactor):
        self._recording = recording
        self._uri = fill_in(uri, spider, recording.stem, datetime.now(UTC))
        self._redactor = redactor
        self._storage: Any = None

    @property
    def target(self) -> str:
        """The address without its login, for people."""
        return self._without_secrets(self._uri)

    def prepare(self, crawler: Crawler) -> None:
        """Find every mistake that can be found without a connection."""
        self._storage = _create_storage(crawler, self._uri)
        if isinstance(self._storage, FTPFeedStorage) and self._storage.timeout is None:
            self._storage.timeout = FTP_TIMEOUT
        self._refuse_own_file()

    async def upload(self, spider: Spider) -> None:
        with tempfile.TemporaryDirectory(prefix="scrapy-blackbox-") as folder:
            # The file itself can lack data that is still in its journal, for example
            # if somebody reads it at this moment.
            copy = Path(folder) / self._recording.name
            await run_in_thread(export, self._recording, copy)
            self._refuse_own_file()
            file: IO[bytes] = await ensure_awaitable(self._storage.open(spider))
            try:
                if isinstance(self._storage, FileFeedStorage):
                    # As private as the recording itself.
                    os.chmod(self._storage.path, 0o600)
                await run_in_thread(_copy, copy, file)
            except BaseException:
                file.close()
                raise
        await ensure_awaitable(self._storage.store(file))

    def describe(self, error: BaseException) -> str:
        text = f"{type(error).__name__}: {error_message(error, self._redactor)}"
        return self._without_secrets(text)

    def _refuse_own_file(self) -> None:
        """Opening the recording as the target would empty it."""
        if not isinstance(self._storage, FileFeedStorage):
            return
        target = Path(self._storage.path)
        if target.exists() and target.samefile(self._recording):
            raise ValueError("this is the recording itself, so there is nothing to do")

    def _without_secrets(self, text: str) -> str:
        for secret in _secrets_in(self._uri):
            text = text.replace(secret, REDACTED)
        return self._redactor.text(text)


def fill_in(uri: str, spider: str, run_id: str, now: datetime) -> str:
    values = {
        "spider": folder_name(spider),
        "run_id": run_id,
        "time": f"{now:%Y-%m-%dT%H-%M-%S}",
    }
    for name, value in values.items():
        uri = uri.replace(f"%({name})s", value)
    return uri


def _secrets_in(uri: str) -> list[str]:
    """The login and the parameters of a URI, the longest text first.

    A password with a "/" or "#" makes the URI wrong, but it is still a password. So
    everything before the last "@" counts.
    """
    scheme, separator, rest = uri.partition("://")
    if not separator or scheme == "file":
        return []
    login = rest.rpartition("@")[0]
    user, _, password = login.partition(":")
    query = rest.rpartition("@")[2].partition("?")[2]
    values = [part.partition("=")[2] for part in query.split("&")]
    found = {login, user, password, query, *values}
    # An error can hold them in another form than the URI.
    found |= {unquote(text) for text in found}
    found |= {quote(text, safe="") for text in found}
    secrets = [text for text in found if len(text) >= MIN_SECRET_LENGTH]
    return sorted(secrets, key=len, reverse=True)


def _create_storage(crawler: Crawler, uri: str) -> Any:
    storages = crawler.settings.getwithbase("FEED_STORAGES")
    scheme = urlsplit(uri).scheme
    if os.name == "nt" and len(scheme) == 1:
        # A drive, such as C:\recordings.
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
