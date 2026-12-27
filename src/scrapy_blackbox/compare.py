"""Compares the items of a recording with the items of its replay."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from scrapy_blackbox.pages import JsonObject


class Outcome(StrEnum):
    SAME = "same"
    CHANGED = "changed"
    FIXED = "fixed"
    BROKEN = "broken"
    CANNOT_REPLAY = "cannot replay"


@dataclass(frozen=True, slots=True)
class Comparison:
    """The outcome for one page, and the fields that led to it."""

    outcome: Outcome
    emptied_fields: list[str] = field(default_factory=list)
    filled_fields: list[str] = field(default_factory=list)


def compare_items(recorded: list[JsonObject], replayed: list[JsonObject]) -> Comparison:
    """Compare items by position.

    Losing a value counts more than gaining one, so a page with both is broken.
    """
    if recorded == replayed:
        return Comparison(Outcome.SAME)
    if not replayed:
        return Comparison(Outcome.BROKEN)
    if not recorded:
        return Comparison(Outcome.FIXED)

    emptied: set[str] = set()
    filled: set[str] = set()
    # The number of items can differ. Only items present in both are compared.
    for before, after in zip(recorded, replayed, strict=False):
        for name in before.keys() | after.keys():
            was_empty = is_empty(before.get(name))
            now_empty = is_empty(after.get(name))
            if now_empty and not was_empty:
                emptied.add(name)
            elif was_empty and not now_empty:
                filled.add(name)

    if emptied:
        outcome = Outcome.BROKEN
    elif filled:
        outcome = Outcome.FIXED
    else:
        outcome = Outcome.CHANGED
    return Comparison(outcome, sorted(emptied), sorted(filled))


def is_empty(value: Any) -> bool:
    """Zero and False are real values, unlike None and empty containers."""
    return value is None or value in ("", [], {})
