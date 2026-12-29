"""Learns how many items a crawl normally yields, from earlier runs.

Many spiders yield another number of items each time. So the smallest of the earlier
runs counts, and only a much smaller number is worth a warning. A false one would soon
teach people to ignore all of them.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from scrapy_blackbox.store.protection import FillCounts, ItemKind

# No items at all are suspicious after a single run with so many.
MIN_ITEMS_BEFORE_NONE = 10

# Fewer items can be a coincidence, so this needs more runs with more items.
MIN_ITEMS_BEFORE_FEW = 30
MIN_RUNS_BEFORE_FEW = 3
FEW_ITEMS = 0.5

# A site can shrink for good reasons, so older runs are forgotten.
MAX_RUNS_TO_COMPARE = 10


# Scrapyd gives each crawl a new number with this argument.
ARGUMENTS_WITHOUT_MEANING = {"_job"}


@dataclass(frozen=True, slots=True)
class CountedRun:
    """A run with its items for each class."""

    run: Hashable
    items: Mapping[str, int]
    # The classes that it warned about. It does not show how many are normal.
    few: frozenset[str] = frozenset()
    # Otherwise it was stopped, for example by a limit.
    is_complete: bool = True
    # The user called it normal, whatever it has.
    is_accepted: bool = False


@dataclass(frozen=True, slots=True)
class ItemDrop:
    """A class of items of which a run yielded much fewer than normally."""

    item_class: str
    items: int
    normal: int

    def __str__(self) -> str:
        return (
            f"{_yielded(self.item_class, self.items)}, normally at least {self.normal}"
        )


class _History:
    """The numbers of one class of items, from the oldest run to the newest."""

    def __init__(self) -> None:
        self._complete: list[tuple[Hashable, int]] = []
        self._stopped: list[tuple[Hashable, int]] = []

    def add(self, run: CountedRun, number: int) -> None:
        # It lost its items too, but its version of the recorder did not warn, or the
        # warning was turned off.
        is_lost = number == 0 and _is_suspicious(0, self.numbers)
        if run.is_accepted or not is_lost:
            runs = self._complete if run.is_complete else self._stopped
            runs.append((run.run, number))

    @property
    def numbers(self) -> list[int]:
        return [number for _, number in self._usable()]

    @property
    def newest_runs(self) -> set[Hashable]:
        """The runs that are enough to notice that items are missing."""
        return {run for run, _ in self._usable()[-MIN_RUNS_BEFORE_FEW:]}

    def _usable(self) -> list[tuple[Hashable, int]]:
        # A crawl that was stopped only saw some pages. But some spiders always stop at
        # a limit, and then such runs are all there is.
        return (self._complete or self._stopped)[-MAX_RUNS_TO_COMPARE:]


class ItemHistory:
    """What the earlier runs say about the number of items."""

    def __init__(self, oldest_first: Iterable[CountedRun] = ()) -> None:
        self._classes: dict[str, _History] = {}
        for run in oldest_first:
            # A class says nothing about the runs before its first one.
            for name in {**self._classes, **run.items}:
                if run.is_accepted or name not in run.few:
                    history = self._classes.setdefault(name, _History())
                    history.add(run, run.items.get(name, 0))

    def find_drops(self, items: Mapping[str, int]) -> list[ItemDrop]:
        return [
            ItemDrop(name, items.get(name, 0), min(history.numbers))
            for name, history in sorted(self._classes.items())
            if _is_suspicious(items.get(name, 0), history.numbers)
        ]

    def newest_runs(self, item_class: str) -> set[Hashable]:
        return self._classes.get(item_class, _History()).newest_runs


def _is_suspicious(now: int, earlier: list[int]) -> bool:
    if not earlier:
        return False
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


def are_all_counted(
    stats: Mapping[str, Any], counts: Mapping[ItemKind, FillCounts]
) -> bool:
    """Whether Scrapy does not know of more items than the recorder.

    The recorder only counts what callbacks yield to requests that are recorded, and it
    can be turned off during the crawl.
    """
    numbers = [stats.get(f"item_{what}_count", 0) for what in ("scraped", "dropped")]
    n_counted = sum(count.items for count in counts.values())
    return all(isinstance(n, int) for n in numbers) and sum(numbers) <= n_counted


def kind_of_crawl(spider_args: Any) -> str:
    """The arguments as a text. Only crawls with the same one can be compared."""
    if not isinstance(spider_args, dict):
        return "null"
    arguments = {
        name: value
        for name, value in spider_args.items()
        if name not in ARGUMENTS_WITHOUT_MEANING
    }
    return json.dumps(arguments, sort_keys=True)


def describe_few_items(item_class: str, items: int) -> str:
    """Tell people about missing items that a recording names."""
    return f"{_yielded(item_class, items)}. Normally there are many more."


def _yielded(item_class: str, items: int) -> str:
    number = f"only {items}" if items else "no"
    return f"The crawl yielded {number} {item_class} items"
