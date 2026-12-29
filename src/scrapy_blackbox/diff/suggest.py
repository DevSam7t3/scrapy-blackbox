"""Suggests a selector for a value that has moved, and tries it on the saved pages.

A wrong suggestion is worse than none. So each query is tried on other items too, both
without the field and with it. One wrong value rules it out, and there must be a proof
that it finds the right one. The best is an item without the field whose value an
earlier run knows. Items with the field only prove a query that names the element. One
that goes by its position, such as the first paragraph, can find something else on other
pages.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum, auto
from itertools import groupby
from typing import Any

from parsel import Selector

from scrapy_blackbox.codec import is_empty
from scrapy_blackbox.diff.examples import Example
from scrapy_blackbox.diff.scope import find_scope
from scrapy_blackbox.diff.search import (
    Place,
    equals_value,
    find_value,
    has_value,
    is_crossed_out,
    looks_like,
)
from scrapy_blackbox.diff.selectors import Query, candidates
from scrapy_blackbox.diff.tree import MAX_TEXT, Node, one_space, parse
from scrapy_blackbox.text import without_tags

# A query may find nothing on this share of the items, such as those that are sold out.
MAX_SHARE_OF_EMPTY = 0.2


class Verdict(Enum):
    """What a query found for one item."""

    NOTHING = auto()
    # Exactly the value that is known
    SAME = auto()
    # A longer text with the known value
    CONTAINS = auto()
    # Something of the same kind. The right value is not known, or has changed.
    SIMILAR = auto()
    WRONG = auto()


@dataclass(slots=True)
class Tally:
    """How well a query did."""

    query: Query
    # For the items without the field, and those with it
    bad: list[Verdict] = field(default_factory=list)
    good: list[Verdict] = field(default_factory=list)

    def is_wrong(self) -> bool:
        return Verdict.WRONG in self.bad or Verdict.WRONG in self.good

    def count(self, *verdicts: Verdict) -> int:
        return sum(each in verdicts for each in self.bad)


@dataclass(frozen=True, slots=True)
class Suggestion:
    query: Query
    # Whether the query belongs into the loop over the items of the page
    is_in_item: bool
    # How many items without the field were tried, and for how many it finds a value
    n_tried: int
    n_found: int
    # For how many it is what an earlier run had, alone or with other text around it
    n_same: int
    n_contains: int
    # How many items of this run have the field, and for how many it finds that value
    n_good: int
    n_good_found: int

    @property
    def code(self) -> str:
        return f"{'item' if self.is_in_item else 'response'}.{self.query.code}"


@dataclass(frozen=True, slots=True)
class _Item:
    """The part of a saved page with one item, and its value as far as it is known."""

    example: Example
    scope: Node
    value: Any
    # Whether the page still shows the value, and not only as an old price
    is_shown: bool
    is_crossed_out: bool = False

    def source(self) -> Selector:
        if self.scope.element is None:
            return Selector(text=self.example.body or "", type="json")
        is_xml = self.example.page["response_class"] == "XmlResponse"
        return Selector(root=self.scope.element, type="xml" if is_xml else "html")


def suggest(
    place: Place,
    bad: Example,
    value: Any,
    kind_of_value: Any,
    others: Iterable[tuple[Example, Any]],
    good: Iterable[Example],
) -> Suggestion | None:
    """The best way to get the value at this place of the bad page.

    ``value`` is what it should be, if that is known, and ``kind_of_value`` any value of
    the field. ``others`` are more items without the field, each with the value that an
    earlier run knows, or None. ``good`` are items of the same run that have it.
    """
    if isinstance(without_tags(kind_of_value), list | dict):
        # A selector would only get a part of it.
        return None
    others, good = list(others), list(good)
    is_part = [bool(each.neighbours) for each in (bad, *good, *(o for o, _ in others))]
    # A page with a single product can have two of them by exception.
    is_in_item = sum(is_part) * 2 > len(is_part)
    source = _Item(bad, place.scope, value, is_shown=True).source()
    tallies = []
    for query in candidates(place, bad.field, bad.data, is_in_item=is_in_item):
        verdict = _judge_place(query.run(source), place, value, bad.page["url"])
        if verdict is not Verdict.WRONG:
            tallies.append(Tally(query, bad=[verdict]))
    shown = one_space(place.shown_value)
    n_known = int(value is not None)
    for item in _load(others):
        n_known += item.value is not None
        tallies = _try(tallies, item, shown, kind_of_value, is_good=False)
    for item in _load((each, each.value) for each in good):
        if item.is_shown:
            tallies = _try(tallies, item, shown, kind_of_value, is_good=True)
    usable = [each for each in tallies if _is_proven(each, n_known)]
    if not usable:
        return None
    # The first of the best ones, since the candidates are in order.
    best = max(usable, key=_quality)
    return Suggestion(
        best.query,
        is_in_item,
        n_tried=len(best.bad),
        n_found=len(best.bad) - best.count(Verdict.NOTHING),
        n_same=best.count(Verdict.SAME),
        n_contains=best.count(Verdict.CONTAINS),
        n_good=len(best.good),
        n_good_found=len(best.good) - best.good.count(Verdict.NOTHING),
    )


def _is_proven(tally: Tally, n_known: int) -> bool:
    """Whether enough of the values are known to be right."""
    if tally.count(Verdict.NOTHING) > MAX_SHARE_OF_EMPTY * len(tally.bad):
        return False
    n_right = tally.count(Verdict.SAME, Verdict.CONTAINS)
    n_good_right = len(tally.good) - tally.good.count(Verdict.NOTHING)
    is_proven = n_right > 0 or (n_good_right > 0 and tally.query.is_named)
    # Some prices change between two runs, but not most of them.
    return is_proven and n_right * 2 >= n_known


def _quality(tally: Tally) -> tuple[bool, int, int]:
    verdicts = [*tally.bad, *tally.good]
    n_found = len(verdicts) - verdicts.count(Verdict.NOTHING)
    return tally.query.is_named, n_found, -verdicts.count(Verdict.CONTAINS)


def _load(examples: Iterable[tuple[Example, Any]]) -> Iterator[_Item]:
    """The items whose page can be read. Only one page is in memory at a time."""

    def page_of(entry: tuple[Example, Any]) -> tuple[str, int]:
        return entry[0].run.id, entry[0].page["id"]

    for _, group in groupby(examples, key=page_of):
        entries = list(group)
        first = entries[0][0]
        tree = parse(first.body or "", first.page["response_class"])
        for example, value in entries if tree is not None else []:
            assert tree is not None
            if (scope := find_scope(tree, example)) is not None:
                places = find_value(scope, value, example.field, example.page["url"])
                # If the callback found it there, it is what the spider wants.
                is_old = (
                    is_empty(example.value)
                    and bool(places)
                    and all(is_crossed_out(place, example.field) for place in places)
                )
                yield _Item(example, scope, value, bool(places) and not is_old, is_old)


def _try(
    tallies: list[Tally], item: _Item, shown: str, kind_of_value: Any, *, is_good: bool
) -> list[Tally]:
    """Judge what each query finds for the item, and keep those that are not wrong."""
    source = item.source()
    for tally in tallies:
        verdict = _judge(tally.query.run(source), item, shown, kind_of_value)
        (tally.good if is_good else tally.bad).append(verdict)
    return [tally for tally in tallies if not tally.is_wrong()]


def _judge(text: str, item: _Item, shown: str, kind_of_value: Any) -> Verdict:
    if not text:
        return Verdict.NOTHING
    if item.value is not None:
        is_known = equals_value(text, item.value, item.example.page["url"])
        if item.is_crossed_out and (is_known or has_value(text, item.value)):
            # The price before the sale, but there is a new one.
            return Verdict.WRONG
        if is_known:
            return Verdict.SAME
        if has_value(text, item.value):
            return Verdict.CONTAINS
        if item.is_shown:
            # The right one is somewhere else on the page.
            return Verdict.WRONG
    is_similar = looks_like(text, shown, kind_of_value)
    return Verdict.SIMILAR if is_similar else Verdict.WRONG


def _judge_place(text: str, place: Place, value: Any, url: str) -> Verdict:
    """The same for the place itself, whose text is known in any case."""
    if value is not None:
        if equals_value(text, value, url):
            return Verdict.SAME
        return Verdict.CONTAINS if has_value(text, value) else Verdict.WRONG
    shown = one_space(place.shown_value)
    is_cut = len(shown) >= MAX_TEXT and text.startswith(shown)
    return Verdict.SIMILAR if text and (text == shown or is_cut) else Verdict.WRONG
