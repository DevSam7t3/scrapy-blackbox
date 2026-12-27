"""Counts how often each field of an item is filled."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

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
