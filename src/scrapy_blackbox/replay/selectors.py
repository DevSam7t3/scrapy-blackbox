"""Notices which selectors match nothing, and where they are in the project."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, NamedTuple

from parsel import Selector

from scrapy_blackbox.source_code import is_library_file

OWN_FOLDER = os.path.dirname(os.path.dirname(__file__)) + os.sep

# The CSS selector that parsel is translating to XPath.
_css_query: ContextVar[str | None] = ContextVar("blackbox_css", default=None)


class Place(NamedTuple):
    """A selector, and the line of the project that uses it."""

    file: str
    line: int
    query: str


@dataclass(slots=True)
class Matches:
    """How often a selector was used on one page, and how often it matched."""

    calls: int = 0
    hits: int = 0


# What happened on one page.
SelectorUse = dict[Place, Matches]

# Returns the page whose callback runs, if there is one.
FindPage = Callable[[], SelectorUse | None]


class _Tracker:
    """Replaces two methods of parsel while a replay needs them.

    ``xpath`` sees every selector, because ``css`` uses it too.
    """

    def __init__(self) -> None:
        self._n_users = 0
        self._undo: Callable[[], None] | None = None
        self._find_page: FindPage = lambda: None

    def start(self, find_page: FindPage) -> None:
        self._find_page = find_page
        self._n_users += 1
        if self._n_users == 1:
            self._replace_methods()

    def stop(self) -> None:
        self._n_users -= 1
        if not self._n_users and self._undo is not None:
            self._undo()
            self._undo = None

    def current_page(self) -> SelectorUse | None:
        return self._find_page() if self._n_users else None

    def _replace_methods(self) -> None:
        original_css, original_xpath = Selector.css, Selector.xpath

        def css(self: Any, query: str) -> Any:
            token = _css_query.set(query)
            try:
                return original_css(self, query)
            finally:
                _css_query.reset(token)

        # The names are those of parsel, because the variables of an XPath are
        # keyword arguments with any other name.
        def xpath(self: Any, query: str, *args: Any, **kwargs: Any) -> Any:
            result = original_xpath(self, query, *args, **kwargs)
            page = tracker.current_page()
            if page is not None:
                _note(page, _css_query.get() or query, bool(result))
            return result

        def undo() -> None:
            Selector.css = original_css  # type: ignore[method-assign]
            Selector.xpath = original_xpath  # type: ignore[method-assign]

        Selector.css = css  # type: ignore[method-assign]
        Selector.xpath = xpath  # type: ignore[method-assign]
        self._undo = undo


def _note(page: SelectorUse, query: str, has_matched: bool) -> None:
    frame: Any = sys._getframe(2)
    while frame is not None:
        file = frame.f_code.co_filename
        if file.startswith(OWN_FOLDER) and file != __file__:
            # Outside of the callback. The selector belongs to Scrapy, for example
            # to the rule of a CrawlSpider.
            return
        if not is_library_file(file) and file != __file__:
            break
        frame = frame.f_back
    if frame is None:
        return
    matches = page.setdefault(Place(file, frame.f_lineno, query), Matches())
    matches.calls += 1
    matches.hits += has_matched


tracker = _Tracker()
