"""The pages of one replay, and what is known about each so far."""

from __future__ import annotations

import logging
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Self

from scrapy import Request
from scrapy.crawler import Crawler
from scrapy.http import Response

from scrapy_blackbox.codec import JsonObject
from scrapy_blackbox.pages import InlineAnswer, RecordedPage
from scrapy_blackbox.redact import Redactor
from scrapy_blackbox.replay.compare import Comparison, Outcome

logger = logging.getLogger(__name__)

SESSION_SETTING = "BLACKBOX_REPLAY_SESSION"

# The number of the page whose callback is running.
current_page: ContextVar[int | None] = ContextVar("blackbox_page", default=None)


@dataclass(frozen=True, slots=True)
class PageResult:
    """How the replay of one page compares with its recording."""

    page: RecordedPage
    comparison: Comparison
    items: list[JsonObject]
    error: str | None = None
    # Why a difference may not be the fault of the spider's code.
    doubts: list[str] = field(default_factory=list)

    @property
    def outcome(self) -> Outcome:
        return self.comparison.outcome


@dataclass(slots=True)
class Session:
    """The pages being replayed and the results so far.

    A page is known by its number, which is its place in ``pages``.
    """

    pages: list[RecordedPage]
    redactor: Redactor
    ignored_fields: frozenset[str] = frozenset()
    results: dict[int, PageResult] = field(default_factory=dict)
    # Requests are recognised by id, because spiders can copy everything else.
    _numbers: dict[int, int] = field(default_factory=dict)
    # Why a page cannot be replayed, even if its callback hides the error.
    _missing: dict[int, str] = field(default_factory=dict)
    _doubts: dict[int, list[str]] = field(default_factory=dict)
    # The inline answers that each page did not use yet.
    _answers: dict[int, list[InlineAnswer]] = field(default_factory=dict)
    _served: set[int] = field(default_factory=set)
    _running: set[int] = field(default_factory=set)
    _blocked: set[str] = field(default_factory=set)

    @classmethod
    def of(cls, crawler: Crawler) -> Self:
        session: Self = crawler.settings[SESSION_SETTING]
        return session

    def add_request(self, request: Request, number: int) -> None:
        self._numbers[request.id] = number

    def number_of(self, response: Response | None) -> int | None:
        if response is None or response.request is None:
            return None
        return self._numbers.get(response.request.id)

    def take_page(self, request: Request) -> int | None:
        """The page that a request asks for, the first time it does."""
        number = self._numbers.get(request.id)
        if number is None or number in self._served:
            return None
        self._served.add(number)
        return number

    def take_answer(
        self, number: int, request: Request, fingerprint: str
    ) -> InlineAnswer | None:
        """The next answer that the page's callback got for such a request."""
        answers = self._answers.setdefault(number, list(self.pages[number].answers))
        url = self.redactor.url(request.url)
        for answer in answers:
            if answer.fits(fingerprint, request.method, url):
                answers.remove(answer)
                return answer
        return None

    def start(self, number: int) -> None:
        self._running.add(number)

    def add_doubt(self, number: int, doubt: str) -> None:
        doubts = self._doubts.setdefault(number, [])
        if doubt not in doubts:
            doubts.append(doubt)

    def connection_blocked(self, target: str) -> None:
        """Remember an attempt to connect. Any thread can make one."""
        number = current_page.get()
        # Some threads do not know their page. Then it can be any of these.
        for each in self._running.copy() if number is None else {number}:
            self.add_doubt(each, f"it tried to connect to {target}")
        if target not in self._blocked:
            self._blocked.add(target)
            logger.warning("The replay blocked a connection to %s.", target)

    def mark_missing(self, number: int, reason: str) -> None:
        """Remember why a page cannot be replayed. The first reason counts."""
        self._missing.setdefault(number, reason)

    def cannot_replay(self, number: int, reason: str) -> None:
        self.mark_missing(number, reason)
        self.add_result(number, Comparison(Outcome.CANNOT_REPLAY))

    def add_result(
        self,
        number: int,
        comparison: Comparison,
        items: list[JsonObject] | None = None,
        error: str | None = None,
    ) -> None:
        self._running.discard(number)
        if number in self.results:
            # The callback failed, but another middleware recovered from it.
            return
        doubts = self._doubts.get(number, [])
        if number in self._missing:
            comparison = Comparison(Outcome.CANNOT_REPLAY)
            error = self._missing[number]
        elif doubts and comparison.outcome is not Outcome.SAME:
            comparison = replace(comparison, outcome=Outcome.UNCERTAIN)
        self.results[number] = PageResult(
            self.pages[number],
            comparison,
            items or [],
            # Requests in the text can hold the secrets of the current settings.
            None if error is None else self.redactor.text(error),
            [self.redactor.text(doubt) for doubt in doubts],
        )

    def finish(self) -> list[PageResult]:
        for number in range(len(self.pages)):
            if number not in self.results:
                self.cannot_replay(
                    number, "the callback did not finish, or the spider closed early"
                )
        return [self.results[number] for number in range(len(self.pages))]
