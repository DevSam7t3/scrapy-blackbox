"""Requests and responses that notice when a value is read that was not saved.

A callback that uses such a value can give another result than in the crawl,
although its code is fine.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from functools import cache
from typing import Any

from scrapy import Request
from scrapy.http import Headers, Response

from scrapy_blackbox.redact import is_redacted

# Called with what was read, such as "response.flags".
OnRead = Callable[[str], None]

UNSAVED_OF_RESPONSE = frozenset({"certificate", "flags", "ip_address", "protocol"})
UNSAVED_OF_REQUEST = frozenset({"cookies", "flags"})

# These read everything, for example to make a copy. That does not show that the
# callback uses it.
LIBRARIES = frozenset(
    {"parsel", "scrapy", "scrapy_blackbox", "scrapy_poet", "w3lib", "web_poet"}
)


def _is_read_by_library() -> bool:
    """Whether a library called the method that calls this function."""
    module = sys._getframe(2).f_globals.get("__name__", "")
    return module.partition(".")[0] in LIBRARIES


class _WatchedHeaders(Headers):
    """Reports each name that is read, or None if all are read. Not its copies.

    It cannot notice ``dict(headers)``, because Python copies that by itself.
    """

    on_read: Callable[[str | None], None] | None = None

    def _report(self, key: str | bytes | None) -> None:
        if self.on_read is not None:
            self.on_read(key.decode("latin-1") if isinstance(key, bytes) else key)

    def __getitem__(self, key: str | bytes) -> bytes | None:
        if not _is_read_by_library():
            self._report(key)
        return super().__getitem__(key)

    def __contains__(self, key: str | bytes) -> bool:  # type: ignore[override]
        if not _is_read_by_library():
            self._report(key)
        return super().__contains__(key)

    def get(self, key: str | bytes, def_val: Any = None) -> bytes | None:
        if not _is_read_by_library():
            self._report(key)
        return super().get(key, def_val)

    def getlist(self, key: str | bytes, def_val: Any = None) -> list[bytes]:
        if not _is_read_by_library():
            self._report(key)
        return super().getlist(key, def_val)

    def items(self) -> Any:
        if not _is_read_by_library():
            self._report(None)
        return super().items()

    def values(self) -> Any:
        if not _is_read_by_library():
            self._report(None)
        return super().values()

    def to_string(self) -> bytes:
        if not _is_read_by_library():
            self._report(None)
        return super().to_string()

    def to_tuple_list(self) -> list[tuple[str, str]]:
        if not _is_read_by_library():
            self._report(None)
        return super().to_tuple_list()

    def to_unicode_dict(self) -> Any:
        if not _is_read_by_library():
            self._report(None)
        return super().to_unicode_dict()


class _Watched:
    """Reports the attributes that the recording does not have."""

    __slots__ = ()

    _unsaved: frozenset[str] = frozenset()
    _on_read: OnRead | None = None

    def __getattribute__(self, name: str) -> Any:
        get = super().__getattribute__
        if name[0] != "_" and name in get("_unsaved") and not _is_read_by_library():
            get("_on_read")(name)
        return get(name)

    def __getattr__(self, name: str) -> Any:
        """Python calls this for a name that does not exist."""
        is_unknown = not hasattr(type(self), name)
        on_read = self._on_read
        if is_unknown and name[0] != "_" and on_read and not _is_read_by_library():
            # The project may use a response class with more attributes.
            on_read(name)
        return super().__getattribute__(name)


@cache
def _watched_class(cls: Any) -> Any:
    """A subclass with the same name, because callbacks can look at it."""
    names = {"__module__": cls.__module__, "__qualname__": cls.__qualname__}
    return type(cls.__name__, (_Watched, cls), names)


def watch_response(response: Response, name: str, on_read: OnRead) -> Response:
    """Return a copy of a response that reports what is read of it."""
    cls: Any = type(response)
    watched: Any = response.replace(cls=_watched_class(cls))
    watched.request = response.request
    watched.headers = _WatchedHeaders(response.headers)
    watched.headers.on_read = _hidden_headers(response.headers, name, on_read)
    watched._unsaved = UNSAVED_OF_RESPONSE
    watched._on_read = lambda attribute: on_read(f"{name}.{attribute}")
    return watched  # type: ignore[no-any-return]


def watched_request(
    name: str, on_read: OnRead, *, has_lost_body: bool, **arguments: Any
) -> Request:
    """Create a request that reports what is read of it."""
    request: Any = _watched_class(Request)(**arguments)
    watch_request_headers(request, name, on_read)
    request._unsaved = UNSAVED_OF_REQUEST | ({"body"} if has_lost_body else set())
    request._on_read = lambda attribute: on_read(f"{name}.{attribute}")
    return request  # type: ignore[no-any-return]


def watch_request_headers(request: Request, name: str, on_read: OnRead) -> None:
    """Report every header that a request does not have.

    The downloader middlewares of the crawl added more, such as User-Agent.
    """
    known = {key.decode("latin-1").lower() for key in request.headers}

    def report(key: str | None) -> None:
        if key is None:
            on_read(f"{name}.headers")
        elif key.lower() not in known:
            on_read(f"{name}.headers[{key!r}]")

    watched = _WatchedHeaders(request.headers)
    watched.on_read = report
    request.headers = watched


def _hidden_headers(
    headers: Headers, name: str, on_read: OnRead
) -> Callable[[str | None], None]:
    """Report the headers that lost a secret."""
    hidden = {
        key.decode("latin-1").lower()
        for key, values in headers.items()
        if any(is_redacted(value.decode("latin-1")) for value in values)
    }

    def report(key: str | None) -> None:
        for each in sorted(hidden) if key is None else [key]:
            if each.lower() in hidden:
                on_read(f"{name}.headers[{each!r}]")

    return report
