"""Compares what a callback did in the crawl with what it does now."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from scrapy_blackbox.codec import JsonObject, has_unsaved_value, is_empty
from scrapy_blackbox.pages import FollowedRequest, RaisedError

# Comparing every item with every other one takes too long for more than this.
MAX_PAIRS_TO_TRY = 250_000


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


@dataclass(slots=True)
class Output:
    """What a callback yielded, and how it ended."""

    items: list[JsonObject] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    # None if the recording only knows their number, or not even that.
    requests: list[FollowedRequest] | None = field(default_factory=list)
    n_requests: int | None = 0
    error: RaisedError | None = None
    # What makes the page count as a failure, such as a required field.
    failures: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class FieldChoice:
    """The fields that count. With ``only``, nothing but that field and errors do."""

    ignored: frozenset[str] = frozenset()
    only: str | None = None

    def select(self, items: list[JsonObject]) -> list[JsonObject]:
        return [
            {name: value for name, value in item.items() if self._counts(name)}
            for item in items
        ]

    def _counts(self, name: str) -> bool:
        return name == self.only if self.only else name not in self.ignored


ALL_FIELDS = FieldChoice()


@dataclass(frozen=True, slots=True)
class Comparison:
    """The outcome for one page, and every difference that led to it."""

    outcome: Outcome
    # It failed in the crawl, and it still fails, perhaps in another way.
    still_fails: bool = False
    emptied_fields: list[str] = field(default_factory=list)
    filled_fields: list[str] = field(default_factory=list)
    # Only the items that are not the same. Their order does not matter.
    different_items: list[ItemPair] = field(default_factory=list)
    n_items: tuple[int, int] = (0, 0)
    has_other_classes: bool = False
    n_requests: tuple[int, int] = (0, 0)
    lost_requests: list[str] = field(default_factory=list)
    new_requests: list[str] = field(default_factory=list)
    has_other_bodies: bool = False
    has_other_error: bool = False


def compare(
    before: Output, now: Output, fields: FieldChoice = ALL_FIELDS
) -> Comparison:
    """Find every difference, and only then decide what they mean together."""
    old_items, new_items = fields.select(before.items), fields.select(now.items)
    pairs = [
        pair
        for pair in _pair_items(old_items, new_items)
        if _text(pair[0]) != _text(pair[1])
    ]
    emptied, filled, has_other_values = _compare_fields(pairs)
    differences: dict[str, Any] = {
        "emptied_fields": sorted(emptied),
        "filled_fields": sorted(filled),
        "different_items": pairs,
        "n_items": (len(old_items), len(new_items)),
        "has_other_error": _is_other_error(before.error, now.error),
    }
    if fields.only is None:
        lost_classes = Counter(before.classes) - Counter(now.classes)
        differences["has_other_classes"] = bool(lost_classes) and len(new_items) >= len(
            old_items
        )
        differences |= _compare_requests(before, now)
    found = Comparison(Outcome.SAME, **differences)

    is_worse = (
        emptied
        or len(new_items) < len(old_items)
        or found.n_requests[1] < found.n_requests[0]
        or (
            found.has_other_error
            and _type(now.error) not in (None, _type(before.error))
        )
        or (now.failures and not before.failures)
    )
    is_only_better = not (
        has_other_values
        or found.has_other_classes
        or found.lost_requests
        or found.has_other_bodies
    )
    had_output = before.items or before.n_requests
    had_problem = before.failures or filled or not had_output
    if found == Comparison(Outcome.SAME, n_items=found.n_items):
        # Two values that were not saved look the same, but they can differ.
        is_certain = not has_unsaved_value(json.dumps(old_items))
        outcome = Outcome.SAME if is_certain else Outcome.UNCERTAIN
    elif is_worse:
        outcome = Outcome.BROKEN
    elif is_only_better and had_problem and not now.failures:
        outcome = Outcome.FIXED
    else:
        outcome = Outcome.CHANGED
    still_fails = bool(before.failures) and (
        bool(now.failures) or outcome is Outcome.SAME
    )
    return Comparison(outcome, still_fails, **differences)


def _compare_fields(pairs: list[ItemPair]) -> tuple[set[str], set[str], bool]:
    """The fields that lost and got a value, and whether others have another one."""
    emptied: set[str] = set()
    filled: set[str] = set()
    has_other_values = False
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
            elif _text(before.get(name)) != _text(after.get(name)):
                has_other_values = True
    return emptied, filled, has_other_values


def _compare_requests(before: Output, now: Output) -> dict[str, Any]:
    if before.n_requests is None or now.requests is None:
        return {}
    n_requests = (before.n_requests, len(now.requests))
    if before.requests is None:
        is_same = n_requests[0] == n_requests[1]
        return {} if is_same else {"n_requests": n_requests}
    old = Counter(request.text for request in before.requests)
    new = Counter(request.text for request in now.requests)
    if old != new:
        return {
            "n_requests": n_requests,
            "lost_requests": list((old - new).elements()),
            "new_requests": list((new - old).elements()),
        }
    has_fingerprints = all(r.fingerprint for r in (*before.requests, *now.requests))
    if has_fingerprints and Counter(before.requests) != Counter(now.requests):
        return {"n_requests": n_requests, "has_other_bodies": True}
    return {}


def _is_other_error(before: RaisedError | None, now: RaisedError | None) -> bool:
    if before is None or now is None:
        return before is not now
    is_known = before.text is not None and now.text is not None
    return before.type != now.type or (is_known and before.text != now.text)


def _type(error: RaisedError | None) -> str | None:
    return None if error is None else error.type


def _pair_items(before: list[JsonObject], after: list[JsonObject]) -> list[ItemPair]:
    """The items that are different, each with the one that it belongs to.

    First come those that share the most values. The order decides about the rest,
    if there are as many items as before.
    """
    is_same_number = len(before) == len(after)
    same = Counter(map(_text, before)) & Counter(map(_text, after))
    old = dict(enumerate(_without_same(before, same)))
    new = dict(enumerate(_without_same(after, same)))
    pairs: list[ItemPair] = []
    if len(old) * len(new) <= MAX_PAIRS_TO_TRY:
        for i, j in _by_shared_values(list(old.values()), list(new.values())):
            if i in old and j in new:
                pairs.append((old.pop(i), new.pop(j)))
    else:
        # A guess, but better than calling all of them lost.
        is_same_number = True
    if is_same_number:
        while old and new:
            pairs.append((old.pop(min(old)), new.pop(min(new))))
    pairs += [(item, None) for item in old.values()]
    pairs += [(None, item) for item in new.values()]
    return pairs


def _by_shared_values(
    old: list[JsonObject], new: list[JsonObject]
) -> list[tuple[int, int]]:
    """Pairs of places, those of the most similar items first."""
    old_values, new_values = map(_filled_values, old), list(map(_filled_values, new))
    shared = [
        (-len(values & others), abs(i - j), i, j)
        for i, values in enumerate(old_values)
        for j, others in enumerate(new_values)
        if not values.isdisjoint(others)
    ]
    return [(i, j) for _, _, i, j in sorted(shared)]


def _filled_values(item: JsonObject) -> frozenset[tuple[str, str]]:
    return frozenset(
        (name, _text(value)) for name, value in item.items() if not is_empty(value)
    )


def _without_same(items: list[JsonObject], same: Counter[str]) -> list[JsonObject]:
    left = same.copy()
    different = []
    for item in items:
        text = _text(item)
        if left[text]:
            left[text] -= 1
        else:
            different.append(item)
    return different


def _text(value: Any) -> str:
    """Tell apart values that Python calls equal, such as True, 1 and 1.0."""
    return json.dumps(value, sort_keys=True)
