"""Decides what to keep of a page once it is known how it went."""

from __future__ import annotations

from collections import Counter
from hashlib import sha256

from scrapy_blackbox.inputs import CALLBACK_OF_RULES
from scrapy_blackbox.options import BodyMode, RecordLevel
from scrapy_blackbox.outcomes import BodyState, Reason
from scrapy_blackbox.records import MIDDLEWARE_STAGE, Page


def failure_reasons(page: Page, empty_is_failure: bool) -> set[Reason]:
    """Everything that went wrong with a finished page."""
    reasons = set(page.reasons)
    if page.error is not None:
        is_middleware = page.error.stage == MIDDLEWARE_STAGE
        reasons.add(Reason.MIDDLEWARE_ERROR if is_middleware else Reason.CALLBACK_ERROR)
    is_rejected = page.is_for_callback and not page.has_started
    if is_rejected and not 200 <= page.status < 300:
        reasons.add(Reason.HTTP_ERROR)
    has_output = (
        page.n_items
        or page.n_requests
        or page.has_inline_requests
        or page.closes_spider
    )
    # A rule of a CrawlSpider without a callback only looks for more links.
    is_parsed = page.has_started and page.request.callback != CALLBACK_OF_RULES
    is_empty = is_parsed and page.is_finished and not has_output
    if is_empty and empty_is_failure and page.error is None:
        reasons.add(Reason.EMPTY_OUTPUT)
    if any(item.missing for item in page.items):
        reasons.add(Reason.MISSING_FIELD)
    if any(item.dropped for item in page.items):
        reasons.add(Reason.FIELD_DROP)
    return reasons


class Selector:
    """Chooses the good pages that are kept as examples."""

    def __init__(self, first_n: int) -> None:
        self._first_n = first_n
        self._good_pages: Counter[str] = Counter()

    def is_among_first(self, page: Page) -> bool:
        """Count a good page, and say whether it is one of the first."""
        callback = page.request.callback
        self._good_pages[callback] += 1
        return self._good_pages[callback] <= self._first_n

    def level(self, page: Page, level: RecordLevel, is_example: bool) -> RecordLevel:
        """How much to save about this page, if its request has this level."""
        if level is not RecordLevel.FAILURES:
            return level
        return RecordLevel.FULL if page.reasons or is_example else RecordLevel.NONE

    def keeps_body(self, page: Page, is_example: bool) -> bool:
        decision = page.request.decision
        if decision.body is BodyMode.ALL or page.reasons or is_example:
            return True
        return _share(decision.key or page.url) < decision.sample


def _share(key: str) -> float:
    """A number from 0 to 1 that is the same for this key in every run.

    Every run therefore keeps the same pages, so runs can be compared.
    """
    return int.from_bytes(sha256(key.encode("utf-8", "replace")).digest()[:8]) / 2**64


def initial_body_state(problem: BodyState | None, body: BodyMode) -> BodyState:
    if body is BodyMode.NONE:
        return BodyState.OFF
    return problem or BodyState.SAVED
