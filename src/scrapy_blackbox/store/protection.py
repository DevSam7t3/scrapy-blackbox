"""Finds the runs that hold the last good pages of each callback.

They are the examples to compare with when a site changes, so they are kept
however old they are.

A run with good pages is not always a good example. If a site changes and the
price of every product silently becomes empty, the pages still look good. The
share of items in which each field is filled shows it. So the runs of a callback
are divided into periods. A period ends when a field is suddenly empty in many
items. The last run of each period is protected: the one before the site changed,
and the newest one, in case the change was intended. So is a run that shows how
well a field was filled, if a later run is a little worse.
"""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass, field

# A field is normally filled if it was once filled in this share of the items.
NORMAL_FILL_RATE = 0.95
# A field was lost if its fill rate is lower than its best one by this much.
SUSPICIOUS_DROP = 0.20
# With fewer items than this, a run does not prove much.
ENOUGH_ITEMS = 50

# A spider whose items change all the time must not fill the disk.
MAX_PERIODS = 10

# (callback, item class)
ItemKind = tuple[str, str]


@dataclass(frozen=True, slots=True)
class FillCounts:
    """How many items of a kind a run yielded, and how often fields were filled."""

    items: int = 0
    filled: dict[str, int] = field(default_factory=dict)

    def rate(self, name: str) -> float:
        return self.filled.get(name, 0) / self.items if self.items else 0.0


@dataclass(frozen=True, slots=True)
class Example:
    """A run, as far as it matters here."""

    run: Hashable
    # Callbacks with at least one good page that a replay can use.
    good_callbacks: frozenset[str]
    fill_counts: dict[ItemKind, FillCounts]


class _Period:
    """Runs of a callback without a sudden loss between them."""

    def __init__(self) -> None:
        # The best fill rate of each field so far, and the newest run that had it.
        # Comparing with the previous run instead would accept a loss that happens
        # in small steps.
        self._best: dict[tuple[ItemKind, str], tuple[float, Hashable]] = {}
        self._most_items = 0
        self.runs: set[Hashable] = set()
        self._proven_run: Hashable = None

    def accepts(self, counts: dict[ItemKind, FillCounts]) -> bool:
        return not any(
            best >= NORMAL_FILL_RATE
            and is_suspicious_drop(best, counts.get(kind, FillCounts()).rate(name))
            for (kind, name), (best, _) in self._best.items()
        )

    def add(self, run: Hashable, counts: dict[ItemKind, FillCounts]) -> None:
        """Make a run the last one of this period."""
        for kind, count in counts.items():
            for name in count.filled:
                rate = count.rate(name)
                best, _ = self._best.get((kind, name), (0.0, None))
                if rate >= best:
                    self._best[kind, name] = (rate, run)
        items = sum(count.items for count in counts.values())
        if items >= min(ENOUGH_ITEMS, self._most_items):
            self._proven_run = run
        self._most_items = max(self._most_items, items)
        # A small run does not replace a large one, but it is kept as well.
        self.runs = {self._proven_run, run} | self._witnesses(counts)

    def _witnesses(self, counts: dict[ItemKind, FillCounts]) -> set[Hashable]:
        """The runs that show how well a field was filled before it got worse.

        Everything here is calculated from the runs that still exist. Without such
        a run, the lower rate would soon be all that is known.
        """
        return {
            run
            for (kind, name), (best, run) in self._best.items()
            if best >= NORMAL_FILL_RATE
            and counts.get(kind, FillCounts()).rate(name) < NORMAL_FILL_RATE
        }


def is_suspicious_drop(before: float, now: float) -> bool:
    # Rounded, because 1.0 - 0.8 is a little less than 0.2 for a computer.
    return round(before - now, 6) >= SUSPICIOUS_DROP


def last_good_examples(oldest_first: list[Example]) -> set[Hashable]:
    """The runs to protect."""
    callbacks = {name for example in oldest_first for name in example.good_callbacks}
    protected: set[Hashable] = set()
    for callback in callbacks:
        for period in _periods(oldest_first, callback):
            protected |= period.runs
    return protected


def _periods(oldest_first: list[Example], callback: str) -> list[_Period]:
    periods: list[_Period] = []
    for example in oldest_first:
        if callback not in example.good_callbacks:
            continue
        counts = {k: c for k, c in example.fill_counts.items() if k[0] == callback}
        fitting = [period for period in periods if period.accepts(counts)]
        # The site is as it was in the oldest fitting period, so the later ones
        # that also fit were only an interruption.
        current = fitting[0] if fitting else _Period()
        periods = [period for period in periods if period not in fitting]
        current.add(example.run, counts)
        periods.append(current)
    # The oldest one is from before all the changes.
    return periods[:1] + periods[1:][1 - MAX_PERIODS :]
