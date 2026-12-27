"""Headers that notice when a callback reads a value that was not saved."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from scrapy.http import Headers

from scrapy_blackbox.redact import REDACTED

# Called with the name of a header, each time it is read.
OnRead = Callable[[str], None]


class WatchedHeaders(Headers):
    """Reports each name that is read. Copies are not watched."""

    on_read: OnRead | None = None

    def __getitem__(self, key: str | bytes) -> bytes | None:
        self._report(key)
        return super().__getitem__(key)

    def get(self, key: str | bytes, def_val: Any = None) -> bytes | None:
        self._report(key)
        return super().get(key, def_val)

    def getlist(self, key: str | bytes, def_val: Any = None) -> list[bytes]:
        # Reading all headers at once ends here too.
        self._report(key)
        return super().getlist(key, def_val)

    def _report(self, key: str | bytes) -> None:
        if self.on_read is not None:
            name = key.decode("latin-1") if isinstance(key, bytes) else key
            self.on_read(name)


def watch_response_headers(headers: Headers, on_hidden: OnRead) -> WatchedHeaders:
    """Report the headers whose value was removed from the recording."""
    hidden = {
        name.decode("latin-1").lower()
        for name, values in headers.items()
        if REDACTED.encode() in values
    }

    def on_read(name: str) -> None:
        if name.lower() in hidden:
            on_hidden(name)

    watched = WatchedHeaders(headers)
    watched.on_read = on_read
    return watched


def watch_request_headers(on_read: OnRead) -> WatchedHeaders:
    """Report every header, because none of a request is saved."""
    watched = WatchedHeaders()
    watched.on_read = on_read
    return watched
