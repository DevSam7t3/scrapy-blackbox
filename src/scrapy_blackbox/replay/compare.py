"""Compares what a callback yielded in the crawl with what it yields now."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field, replace
from enum import StrEnum

from scrapy_blackbox.codec import JsonObject, has_unsaved_value, is_empty

# Comparing every item with every other one takes too long for more than this.
MAX_PAIRS_TO_TRY = 40_000


class Outcome(StrEnum):
    SAME = "same"
    CHANGED = "changed"
    FIXED = "fixed"
    BROKEN = "broken"
    # The recording does not hold everything that is needed to tell.
    UNCERTAIN = "uncertain"
    CANNOT_REPLAY = "cannot replay"


# An item before and after. One of them is None if there is no such item.
ItemPair = tuple[JsonObject | None, JsonObject | None]


@dataclass(frozen=True, slots=True)
class FieldChoice:
    """The fields that count. Without ``only``, these are all but the ignored ones."""

    ignored: frozenset[str] = frozenset()
    only: str | None = None

    def select(self, items: list[JsonObject]) -> list[JsonObject]:
        return [
            {name: value for name, value in item.items() if self._counts(name)}
            for item in items
        ]

    def _counts(self, name: str) -> bool:
        return name == self.only if self.only else name not in self.ignored


@dataclass(frozen=True, slots=True)
class Comparison:
    """The outcome for one page, and the differences that led to it."""

    outcome: Outcome
    emptied_fields: list[str] = field(default_factory=list)
    filled_fields: list[str] = field(default_factory=list)
    # Only the items that are not the same.
    different_items: list[ItemPair] = field(default_factory=list)
    n_items: tuple[int, int] = (0, 0)
    n_requests: tuple[int, int] = (0, 0)
    # Empty if the recording only knows the number of requests.
    lost_requests: list[str] = field(default_factory=list)
    new_requests: list[str] = field(default_factory=list)


ALL_FIELDS = FieldChoice()


def compare_items(
    recorded: list[JsonObject],
    replayed: list[JsonObject],
    fields: FieldChoice = ALL_FIELDS,
) -> Comparison:
    """Compare the fields that count.

    Losing an item or a value counts more than gaining one, so a page with both
    is broken.
    """
    recorded, replayed = fields.select(recorded), fields.select(replayed)
    n_items = (len(recorded), len(replayed))
    recorded_text = _as_text(recorded)
    if recorded_text == _as_text(replayed):
        # Two values that were not saved look the same, but they can differ.
        is_certain = not has_unsaved_value(recorded_text)
        outcome = Outcome.SAME if is_certain else Outcome.UNCERTAIN
        return Comparison(outcome, n_items=n_items)
    emptied: set[str] = set()
    filled: set[str] = set()
    pairs = _pair_items(recorded, replayed)
    for before, after in pairs:
        if before is None or after is None:
            continue
        for name in before.keys() | after.keys():
            was_empty = is_empty(before.get(name))
            now_empty = is_empty(after.get(name))
            if now_empty and not was_empty:
                emptied.add(name)
            elif was_empty and not now_empty:
                filled.add(name)

    if emptied or len(replayed) < len(recorded):
        outcome = Outcome.BROKEN
    elif filled or not recorded:
        outcome = Outcome.FIXED
    else:
        outcome = Outcome.CHANGED
    different = [pair for pair in pairs if _differs(pair)]
    return Comparison(outcome, sorted(emptied), sorted(filled), different, n_items)


def _pair_items(
    recorded: list[JsonObject], replayed: list[JsonObject]
) -> list[ItemPair]:
    """Find out which items belong together.

    With equal numbers, the order tells. Otherwise items that are the same belong
    together, and then those that share the most values.
    """
    if len(recorded) == len(replayed):
        return list(zip(recorded, replayed, strict=True))
    same = Counter(map(_item_text, recorded)) & Counter(map(_item_text, replayed))
    before = _without_same(recorded, same)
    after = _without_same(replayed, same)
    pairs: list[ItemPair] = []
    if len(before) * len(after) <= MAX_PAIRS_TO_TRY:
        shared = [
            (_count_shared(old, new), -abs(i - j), -i, -j)
            for i, old in enumerate(before)
            for j, new in enumerate(after)
        ]
        left_before, left_after = dict(enumerate(before)), dict(enumerate(after))
        for count, _, minus_i, minus_j in sorted(shared, reverse=True):
            if count and -minus_i in left_before and -minus_j in left_after:
                pairs.append((left_before.pop(-minus_i), left_after.pop(-minus_j)))
        before, after = list(left_before.values()), list(left_after.values())
    # Nothing tells which of these belong together.
    pairs += [(item, None) for item in before]
    pairs += [(None, item) for item in after]
    return pairs


def _without_same(items: list[JsonObject], same: Counter[str]) -> list[JsonObject]:
    left = same.copy()
    different = []
    for item in items:
        text = _item_text(item)
        if left[text]:
            left[text] -= 1
        else:
            different.append(item)
    return different


def _count_shared(before: JsonObject, after: JsonObject) -> int:
    return sum(
        not is_empty(value) and _item_text(value) == _item_text(after.get(name))
        for name, value in before.items()
    )


def compare_requests(
    comparison: Comparison,
    recorded: list[str] | None,
    n_recorded: int,
    replayed: list[str],
) -> Comparison:
    """Add what the callback follows to a comparison of its items.

    ``recorded`` is None if the recording only knows their number. A callback that
    follows fewer requests loses pages, so that is broken.
    """
    lost = new = Counter[str]()
    if recorded is not None:
        lost = Counter(recorded) - Counter(replayed)
        new = Counter(replayed) - Counter(recorded)
    if len(replayed) == n_recorded and not lost and not new:
        return comparison
    outcome = comparison.outcome
    if len(replayed) < n_recorded:
        outcome = Outcome.BROKEN
    elif outcome is Outcome.SAME:
        had_output = n_recorded or comparison.n_items[0]
        outcome = Outcome.CHANGED if had_output else Outcome.FIXED
    return replace(
        comparison,
        outcome=outcome,
        n_requests=(n_recorded, len(replayed)),
        lost_requests=list(lost.elements()),
        new_requests=list(new.elements()),
    )


def _differs(pair: ItemPair) -> bool:
    return _item_text(pair[0]) != _item_text(pair[1])


def _item_text(item: object) -> str:
    """Tell apart values that Python calls equal, such as True, 1 and 1.0."""
    return json.dumps(item, sort_keys=True)


def _as_text(items: list[JsonObject]) -> str:
    return json.dumps(items, sort_keys=True)
