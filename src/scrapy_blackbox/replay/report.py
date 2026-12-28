"""The results of a replay, and which selectors explain them."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from scrapy_blackbox.codec import JsonObject
from scrapy_blackbox.outcomes import Reason
from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.replay.compare import Comparison, Outcome
from scrapy_blackbox.replay.selectors import Place, SelectorUse

# These come from the callback, so a selector can be the cause.
REASONS_OF_CALLBACK = frozenset(
    {Reason.CALLBACK_ERROR, Reason.EMPTY_OUTPUT, Reason.MISSING_FIELD}
)


@dataclass(frozen=True, slots=True)
class PageResult:
    """How the replay of one page compares with its recording."""

    page: RecordedPage
    comparison: Comparison
    items: list[JsonObject]
    error: str | None = None
    # Why a difference may not be the fault of the spider's code.
    doubts: list[str] = field(default_factory=list)
    selectors: SelectorUse = field(default_factory=dict)

    @property
    def outcome(self) -> Outcome:
        return self.comparison.outcome

    @property
    def still_fails(self) -> bool:
        """It failed in the crawl, and the current code does not change that."""
        is_failure = not REASONS_OF_CALLBACK.isdisjoint(self.page.reasons)
        return is_failure and self.outcome is Outcome.SAME

    @property
    def has_problem(self) -> bool:
        is_worse = self.outcome in (Outcome.BROKEN, Outcome.UNCERTAIN)
        return is_worse or self.still_fails


@dataclass(frozen=True, slots=True)
class EmptySelector:
    """A selector that matched nothing on at least one page."""

    callback: str
    place: Place
    n_pages: int
    n_empty: int
    # It is the likely cause of a problem. Many selectors are optional.
    is_suspicious: bool


@dataclass(frozen=True, slots=True)
class ReplayReport:
    pages: list[PageResult]
    # Where the spider's code tried to connect to.
    blocked: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def empty_selectors(self) -> list[EmptySelector]:
        """The suspicious ones first, and of those the most frequent ones."""
        by_callback: dict[str, list[PageResult]] = defaultdict(list)
        for page in self.pages:
            by_callback[page.page.shown_callback].append(page)
        found = [
            selector
            for callback, pages in by_callback.items()
            for selector in _empty_selectors(callback, pages)
        ]
        return sorted(found, key=lambda s: (not s.is_suspicious, -s.n_empty, s.place))


def _empty_selectors(callback: str, pages: list[PageResult]) -> list[EmptySelector]:
    used: dict[Place, int] = defaultdict(int)
    empty_on_bad: dict[Place, int] = defaultdict(int)
    empty_on_good: dict[Place, int] = defaultdict(int)
    for page in pages:
        for place, matches in page.selectors.items():
            used[place] += 1
            if not matches.hits:
                (empty_on_bad if page.has_problem else empty_on_good)[place] += 1
    # A selector that is also empty on good pages is probably an optional one.
    suspects = {place for place in empty_on_bad if place not in empty_on_good}
    suspects = suspects or set(empty_on_bad)
    return [
        EmptySelector(
            callback,
            place,
            n_pages,
            empty_on_bad[place] + empty_on_good[place],
            place in suspects,
        )
        for place, n_pages in used.items()
        if empty_on_bad[place] + empty_on_good[place]
    ]
