"""The results of a replay, and which selectors explain them."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from scrapy_blackbox.codec import JsonObject
from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.replay.compare import Comparison, Outcome
from scrapy_blackbox.replay.selectors import Matches, Place, SelectorUse

# A line with more selectors than this makes a new one for each page or row.
MAX_SELECTORS_IN_LINE = 5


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
        return self.comparison.still_fails

    @property
    def is_fine(self) -> bool:
        is_good = self.outcome in (Outcome.SAME, Outcome.FIXED)
        return is_good and not self.still_fails

    @property
    def has_problem(self) -> bool:
        is_worse = self.outcome in (Outcome.BROKEN, Outcome.UNCERTAIN)
        return is_worse or self.still_fails


@dataclass(frozen=True, slots=True)
class EmptySelector:
    """A selector that matched nothing, at least once."""

    callback: str
    place: Place
    # How many pages used it, and on how many it never matched.
    n_pages: int
    n_empty: int
    # On how many pages it only matched sometimes, such as in some rows.
    n_partial: int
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
        return sorted(
            found,
            key=lambda s: (not s.is_suspicious, -s.n_empty, -s.n_partial, s.place),
        )


def _empty_selectors(callback: str, pages: list[PageResult]) -> list[EmptySelector]:
    uses = _with_similar_together([page.selectors for page in pages])
    counts: dict[Place, list[int]] = defaultdict(lambda: [0, 0, 0])
    fails_on_bad: set[Place] = set()
    fails_on_good: set[Place] = set()
    for page, use in zip(pages, uses, strict=True):
        for place, matches in use.items():
            counts[place][0] += 1
            if matches.hits == matches.calls:
                continue
            counts[place][1 if not matches.hits else 2] += 1
            if page.has_problem:
                fails_on_bad.add(place)
            elif page.is_fine:
                fails_on_good.add(place)
    # A selector that also fails on good pages is probably an optional one.
    suspects = (fails_on_bad - fails_on_good) or fails_on_bad
    return [
        EmptySelector(callback, place, n_pages, n_empty, n_partial, place in suspects)
        for place, (n_pages, n_empty, n_partial) in counts.items()
        # In a list, some rows often lack something. Not worth a line by itself.
        if n_empty or place in suspects
    ]


def _with_similar_together(uses: list[SelectorUse]) -> list[SelectorUse]:
    """Join the selectors of a line that makes one from a variable."""
    by_line: dict[tuple[str, int], dict[str, None]] = defaultdict(dict)
    for use in uses:
        for file, line, query in use:
            by_line[file, line][query] = None
    names = {
        line: f"{next(iter(queries))} and similar ones"
        for line, queries in by_line.items()
        if len(queries) > MAX_SELECTORS_IN_LINE
    }
    if not names:
        return uses
    joined = []
    for use in uses:
        together: SelectorUse = {}
        for place, matches in use.items():
            query = names.get((place.file, place.line), place.query)
            total = together.setdefault(place._replace(query=query), Matches())
            total.calls += matches.calls
            total.hits += matches.hits
        joined.append(together)
    return joined
