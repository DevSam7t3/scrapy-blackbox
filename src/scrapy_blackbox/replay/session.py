"""The pages of one replay, and what is known about each so far."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Self

from scrapy import Request
from scrapy.crawler import Crawler
from scrapy.http import Response

from scrapy_blackbox.codec import JsonObject
from scrapy_blackbox.config import Config
from scrapy_blackbox.pages import InlineAnswer, RecordedPage
from scrapy_blackbox.redact import is_redacted
from scrapy_blackbox.replay.compare import Comparison, FieldChoice, Outcome
from scrapy_blackbox.replay.report import PageResult
from scrapy_blackbox.replay.selectors import SelectorUse

logger = logging.getLogger(__name__)

SESSION_SETTING = "BLACKBOX_REPLAY_SESSION"


@dataclass(slots=True, eq=False)
class PageInReplay:
    """One recorded page, from its request to its result."""

    page: RecordedPage
    # The inline answers that its callback did not use yet.
    answers: list[InlineAnswer]
    is_requested: bool = False
    # Its callback started and has no result yet.
    is_running: bool = False
    # Why it cannot be replayed, even if its callback hides the error.
    problem: str | None = None
    doubts: list[str] = field(default_factory=list)
    selectors: SelectorUse = field(default_factory=dict)
    result: PageResult | None = None

    def add_doubt(self, doubt: str) -> None:
        if doubt not in self.doubts:
            self.doubts.append(doubt)

    def note_unsaved_value(self, name: str) -> None:
        """The callback read a value that the recording does not have."""
        # A thread does not always know which page it works for. Other components
        # also read values, but before the callback runs.
        if self.is_running and current_page.get() in (self, None):
            self.add_doubt(f"it read {name}, which is not saved")

    def take_answer(
        self, method: str, url: str, fingerprint: str | None
    ) -> InlineAnswer | None:
        """The next answer that the callback got for such a request."""
        fits = [a for a in self.answers if fingerprint and a.fingerprint == fingerprint]
        if not fits:
            # The fingerprint differs if the URL had a secret, because the replay
            # does not know it. Old recordings have no fingerprints.
            fits = [
                answer
                for answer in self.answers
                if (answer.method, answer.url) == (method, url)
                and (not fingerprint or not answer.fingerprint or is_redacted(url))
            ]
        if not fits:
            return None
        self.answers.remove(fits[0])
        return fits[0]


# The page whose callback is running.
current_page: ContextVar[PageInReplay | None] = ContextVar(
    "blackbox_page", default=None
)


def selectors_of_current_page() -> SelectorUse | None:
    page = current_page.get()
    return page.selectors if page is not None and page.is_running else None


class Session:
    """All pages of a replay."""

    def __init__(
        self,
        pages: Iterable[RecordedPage],
        config: Config,
        fields: FieldChoice,
    ) -> None:
        self.pages = [PageInReplay(page, list(page.answers)) for page in pages]
        self.config = config
        self.redactor = config.redactor()
        self.fields = fields
        # Requests are recognised by id, because spiders can copy everything else.
        self._by_request: dict[int, PageInReplay] = {}
        # Where the spider tried to connect to, without repetitions.
        self.blocked: dict[str, None] = {}

    @classmethod
    def of(cls, crawler: Crawler) -> Self:
        session: Self = crawler.settings[SESSION_SETTING]
        return session

    @property
    def progress(self) -> int:
        """A number that grows while the replay makes progress."""
        return sum(page.is_requested + (page.result is not None) for page in self.pages)

    def add_request(self, request: Request, page: PageInReplay) -> None:
        self._by_request[request.id] = page

    def page_of(self, response: Response | None) -> PageInReplay | None:
        if response is None or response.request is None:
            return None
        return self._by_request.get(response.request.id)

    def take_page(self, request: Request) -> PageInReplay | None:
        """The page that a request asks for, the first time it does."""
        page = self._by_request.get(request.id)
        if page is None or page.is_requested:
            return None
        page.is_requested = True
        return page

    def connection_blocked(self, target: str) -> None:
        """Remember an attempt to connect. Any thread can make one."""
        current = current_page.get()
        for page in self.pages:
            # Some threads do not know their page. Then it can be any of these.
            if page is current or (current is None and page.is_running):
                page.add_doubt(f"it tried to connect to {target}")
        if target not in self.blocked:
            self.blocked[target] = None
            logger.warning("The replay blocked a connection to %s.", target)

    def cannot_replay(self, page: PageInReplay, reason: str) -> None:
        page.problem = page.problem or reason
        self.add_result(page, Comparison(Outcome.CANNOT_REPLAY))

    def add_result(
        self,
        page: PageInReplay,
        comparison: Comparison,
        items: list[JsonObject] | None = None,
        error: str | None = None,
    ) -> None:
        page.is_running = False
        if page.result is not None:
            # The callback failed, but another middleware recovered from it.
            return
        if page.problem is not None:
            comparison = Comparison(Outcome.CANNOT_REPLAY)
            error = page.problem
        elif page.doubts and comparison.outcome is not Outcome.SAME:
            comparison = replace(comparison, outcome=Outcome.UNCERTAIN)
        page.result = PageResult(
            page.page,
            comparison,
            items or [],
            # Requests in the text can hold the secrets of the current settings.
            None if error is None else self.redactor.text(error),
            [self.redactor.text(doubt) for doubt in page.doubts],
            page.selectors,
        )

    def give_up(self, seconds: float) -> None:
        """Mark the callbacks that wait for something that never comes."""
        for page in self.pages:
            if page.is_running:
                logger.warning("Gave up waiting for the callback of %s", page.page.url)
                self.cannot_replay(
                    page,
                    f"the callback made no progress for {seconds:g} seconds. It may "
                    "wait for something that start() does, which a replay does not run",
                )

    def finish(self) -> list[PageResult]:
        results = []
        for page in self.pages:
            if page.result is None:
                self.cannot_replay(
                    page, "the callback did not finish, or the spider closed early"
                )
            assert page.result is not None
            results.append(page.result)
        return results
