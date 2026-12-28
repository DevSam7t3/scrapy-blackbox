"""Counts how often each field of an item is filled."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Mapping
from typing import Any

from scrapy_blackbox.store.baseline import Baseline, FieldDrop
from scrapy_blackbox.store.protection import ENOUGH_ITEMS, FillCounts, ItemKind

# One broken selector must not fill the disk with examples.
MAX_EXAMPLES_OF_DROP = 50

# A field is lost if it is empty in so many of the last items. A few empty ones are
# normal, and must not count as failures.
LAST_ITEMS = 20
EMPTY_OF_LAST_ITEMS = 5

EMPTY_CONTAINERS = (str, bytes, list, tuple, dict, set, frozenset)


def is_empty_value(value: Any) -> bool:
    """Whether a value is None, or empty text or container. Zero is a value."""
    return value is None or (type(value) in EMPTY_CONTAINERS and not value)


class FieldStats:
    """The number of items and filled fields, per callback and item class."""

    def __init__(self) -> None:
        self._items: Counter[tuple[str, str]] = Counter()
        self._filled: Counter[tuple[str, str, str]] = Counter()

    def add(self, callback: str, item_class: str, fields: Mapping[str, Any]) -> None:
        self._items[callback, item_class] += 1
        for name, value in fields.items():
            # Adding zero keeps a field that is never filled.
            self._filled[callback, item_class, str(name)] += not is_empty_value(value)

    def rows(self) -> Iterable[dict[str, Any]]:
        for (callback, item_class, name), filled in self._filled.items():
            yield {
                "callback": callback,
                "item_class": item_class,
                "field": name,
                "items": self._items[callback, item_class],
                "filled": filled,
            }

    def counts(self) -> dict[ItemKind, FillCounts]:
        found = {kind: FillCounts(items) for kind, items in self._items.items()}
        for (callback, item_class, name), filled in self._filled.items():
            found[callback, item_class].filled[name] = filled
        return found


class _WatchedField:
    """The last values of one field, and the pages that are kept as examples."""

    def __init__(self) -> None:
        self._last: deque[bool] = deque(maxlen=LAST_ITEMS)
        self._examples: set[int] = set()

    def is_lost(self, is_empty: bool, request_id: int) -> bool:
        """Whether the page of this value is an example of a lost field."""
        self._last.append(is_empty)
        if not is_empty or sum(self._last) < EMPTY_OF_LAST_ITEMS:
            return False
        if len(self._examples) < MAX_EXAMPLES_OF_DROP:
            self._examples.add(request_id)
        return request_id in self._examples


class FieldWatcher:
    """Notices fields that are empty, although they are normally filled."""

    def __init__(self, baseline: Baseline | None = None) -> None:
        self._baseline = baseline or Baseline()
        self._watched: defaultdict[tuple[str, str, str], _WatchedField]
        self._watched = defaultdict(_WatchedField)

    def lost_fields(
        self, request_id: int, callback: str, item_class: str, fields: Mapping[str, Any]
    ) -> list[str]:
        """The empty fields of an item whose page is worth keeping for them."""
        return [
            name
            for name in self._baseline.normal_fields(callback, item_class)
            if self._watched[callback, item_class, name].is_lost(
                is_empty_value(fields.get(name)), request_id
            )
        ]

    def find_drops(self, stats: FieldStats) -> list[FieldDrop]:
        return self._baseline.find_drops(stats.counts())

    def is_learning(self, stats: FieldStats) -> bool:
        """Whether this run has enough items of a kind that no earlier run had."""
        return any(
            count.items >= ENOUGH_ITEMS and kind not in self._baseline.rates
            for kind, count in stats.counts().items()
        )
