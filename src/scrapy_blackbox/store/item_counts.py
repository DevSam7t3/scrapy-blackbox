"""Learns how many items a crawl normally yields, from earlier runs.

Many spiders yield another number of items each time. So the smallest of the earlier
runs counts, and only a much smaller number is worth a warning. A false one would soon
teach people to ignore all of them.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass, field

from scrapy_blackbox.store.protection import FillCounts, ItemKind

# No items at all are suspicious after a single run with so many.
MIN_ITEMS_BEFORE_NONE = 10

# Fewer items can be a coincidence, so this needs more runs with more items.
MIN_ITEMS_BEFORE_FEW = 30
MIN_RUNS_BEFORE_FEW = 3
FEW_ITEMS = 0.5

# A site can shrink for good reasons, so older runs are forgotten.
MAX_RUNS_TO_COMPARE = 10


@dataclass(frozen=True, slots=True)
class CountedRun:
    """A run that ended normally, with its items for each class."""

    run: Hashable
    items: Mapping[str, int]
    # The classes that it warned about. It does not show how many are normal.
    few: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ItemDrop:
    """A class of items of which a run yielded much fewer than normally."""

    item_class: str
    items: int
    normal: int

    def __str__(self) -> str:
        number = f"only {self.items}" if self.items else "no"
        return (
            f"The crawl yielded {number} {self.item_class} items, and earlier ones at "
            f"least {self.normal}"
        )


@dataclass(slots=True)
class _History:
    """The numbers of one class of items, from the oldest run to the newest."""

    items: list[int] = field(default_factory=list)
    runs: list[Hashable] = field(default_factory=list)


class ItemHistory:
    """What the earlier runs say about the number of items."""

    def __init__(self, oldest_first: Iterable[CountedRun] = ()) -> None:
        self._classes: dict[str, _History] = {}
        for run in oldest_first:
            # A class says nothing about the runs before its first one.
            for name in {**self._classes, **run.items}:
                if name in run.few:
                    continue
                history = self._classes.setdefault(name, _History())
                history.items.append(run.items.get(name, 0))
                history.runs.append(run.run)

    def find_drops(self, items: Mapping[str, int]) -> list[ItemDrop]:
        drops = []
        for name, history in sorted(self._classes.items()):
            now, last = items.get(name, 0), history.items[-MAX_RUNS_TO_COMPARE:]
            if _is_suspicious(now, last):
                drops.append(ItemDrop(name, now, min(last)))
        return drops

    def newest_runs(self, item_class: str) -> set[Hashable]:
        """The runs that are needed to notice few items of a class."""
        history = self._classes.get(item_class, _History())
        return set(history.runs[-MIN_RUNS_BEFORE_FEW:])


def _is_suspicious(now: int, earlier: list[int]) -> bool:
    smallest = min(earlier)
    if now == 0 and smallest >= MIN_ITEMS_BEFORE_NONE:
        return True
    return (
        len(earlier) >= MIN_RUNS_BEFORE_FEW
        and smallest >= MIN_ITEMS_BEFORE_FEW
        and now < smallest * FEW_ITEMS
    )


def count_items(counts: Mapping[ItemKind, FillCounts]) -> dict[str, int]:
    """The items of each class, whatever callback yielded them."""
    items: Counter[str] = Counter()
    for (_, item_class), count in counts.items():
        items[item_class] += count.items
    return dict(items)


def describe_few_items(item_class: str, items: int) -> str:
    """Tell people about missing items that a recording names."""
    number = f"only {items}" if items else "no"
    return f"The crawl yielded {number} {item_class} items. Earlier ones had many more."
