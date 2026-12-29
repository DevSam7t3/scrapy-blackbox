"""Finds out why a field is empty on one page, although another page has it."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from scrapy_blackbox.diff.examples import Example
from scrapy_blackbox.diff.headers import HeaderChange, compare_headers
from scrapy_blackbox.diff.outline import Line, compare_around
from scrapy_blackbox.diff.scope import find_scope
from scrapy_blackbox.diff.search import (
    Place,
    find_value,
    looks_like,
    only_exact,
    places_like,
    rank,
)
from scrapy_blackbox.diff.tree import Node, parse, title

# With fewer common names of elements, two pages are of another kind.
MIN_COMMON_NAMES = 0.4

# With fewer names, only their tags are compared. One new class would change a lot.
FEW_NAMES = 5

# Nearly every page has these.
COMMON_TAGS = {"html", "head", "body", "title", "meta", "link", "script", "style", "$"}


class Cause(StrEnum):
    """The likely reason. It is never certain."""

    # The value is in another place now.
    MOVED = "moved"
    # A selector for the old place still finds a value.
    SAME_PLACE = "same_place"
    # The value is only in a script now.
    IN_CODE = "in_code"
    # The old place has a text that is no such value, such as "Sold out".
    OTHER_TEXT = "other_text"
    # The old place is empty or gone, and no new one was found.
    GONE = "gone"
    OTHER_PAGE = "other_page"
    # A header says that a check for robots answered instead of the site.
    ROBOT_CHECK = "robot_check"
    # The value is not in the good page, so nothing can be said.
    NOT_FOUND = "not_found"
    # The page has several items, and it is not clear which part belongs to this one.
    UNCLEAR_ITEM = "unclear_item"
    NO_BODY = "no_body"


@dataclass(frozen=True, slots=True)
class Finding:
    """What the pages say about the value."""

    cause: Cause
    # Where the value was in the good page
    good_place: Place | None = None
    # Where the bad page has it, or a similar one, or what is at the old place
    bad_place: Place | None = None
    has_same_value: bool = False


@dataclass(frozen=True, slots=True)
class Comparison:
    good: Example
    bad: Example
    # Whether both have the same item, in different runs
    is_same_item: bool
    finding: Finding
    good_title: str = ""
    bad_title: str = ""
    # The element around the value that both pages have, and what differs in it
    surroundings: list[str] = field(default_factory=list)
    lines: list[Line] = field(default_factory=list)
    # The telling headers that differ
    headers: list[HeaderChange] = field(default_factory=list)


def compare(good: Example, bad: Example, *, is_same_item: bool) -> Comparison:
    good_tree, bad_tree = _tree(good), _tree(bad)
    headers = compare_headers(good, bad)
    if any(header.is_check_for_robots for header in headers):
        finding = Finding(Cause.ROBOT_CHECK)
    else:
        finding = _find_cause(good, good_tree, bad, bad_tree, is_same_item=is_same_item)
    surroundings: list[str] = []
    lines: list[Line] = []
    bad_scope = None if bad_tree is None else find_scope(bad_tree, bad)
    # Another item at the same place says nothing about what changed.
    is_other_item = finding.cause is Cause.SAME_PLACE and not is_same_item
    has_changes = finding.cause is not Cause.OTHER_PAGE and not is_other_item
    if finding.good_place and bad_scope and has_changes:
        place = finding.bad_place
        surroundings, lines = compare_around(finding.good_place, bad_scope, place)
    return Comparison(
        good,
        bad,
        is_same_item,
        finding,
        title(good_tree),
        title(bad_tree),
        surroundings,
        lines,
        headers,
    )


def _tree(example: Example) -> Node | None:
    if example.body is None:
        return None
    return parse(example.body, example.page["response_class"])


def _find_cause(
    good: Example,
    good_tree: Node | None,
    bad: Example,
    bad_tree: Node | None,
    *,
    is_same_item: bool,
) -> Finding:
    if bad.body is None:
        return Finding(Cause.NO_BODY)
    if good_tree is None:
        return Finding(Cause.NOT_FOUND)
    if bad_tree is None or _has_error_status(good, bad):
        return Finding(Cause.OTHER_PAGE)
    good_scope, bad_scope = find_scope(good_tree, good), find_scope(bad_tree, bad)
    if is_same_item and not bad.neighbours:
        # The item belongs to the whole bad page, so its places can only be compared
        # with those in the whole good page.
        good_scope = good_tree
    if good_scope is None or bad_scope is None:
        return Finding(Cause.UNCLEAR_ITEM)
    known = find_value(good_scope, good.value, good.field, good.page["url"])
    if is_same_item and known:
        now = find_value(bad_scope, good.value, good.field, bad.page["url"])
        if (finding := _follow_value(known, now)) is not None:
            return finding
    if _common_names(good_tree, bad_tree) < MIN_COMMON_NAMES:
        return Finding(Cause.OTHER_PAGE, next(iter(known), None))
    if not known:
        return Finding(Cause.NOT_FOUND)
    return _find_other_value(known, bad_scope, good)


def _follow_value(known: list[Place], now: list[Place]) -> Finding | None:
    """What became of the same value, or None if it left without a new place.

    Pages often show a value more than once, such as a name in the title too. The
    places that still have it cannot explain why it is missing.
    """
    paths_known = {place.path_in_scope for place in known}
    paths_now = {place.path_in_scope for place in now}
    known = only_exact(known)
    lost = [place for place in known if place.path_in_scope not in paths_now]
    new = [place for place in now if place.path_in_scope not in paths_known]
    if not lost and now:
        still = next(p for p in now if p.path_in_scope == known[0].path_in_scope)
        return Finding(Cause.SAME_PLACE, known[0], still, has_same_value=True)
    if lost and new:
        is_in_code = new[0].node.is_code and not lost[0].node.is_code
        cause = Cause.IN_CODE if is_in_code else Cause.MOVED
        return Finding(cause, lost[0], new[0], has_same_value=True)
    return None


def _find_other_value(known: list[Place], bad_scope: Node, good: Example) -> Finding:
    """Look for another value of the same kind, such as a new price.

    The value itself is not there, or belongs to another product.
    """
    # Places that are as likely as the best one. The others prove little.
    known = only_exact(known)
    best = rank(known[0], good.field)
    known = [place for place in known if rank(place, good.field) == best]
    texts: dict[tuple[str, ...], list[Place]] = {}
    for place in places_like(bad_scope, known):
        texts.setdefault(place.path_in_scope, []).append(place)
    lost = [
        place
        for place in known
        if not any(
            looks_like(other.shown_value, place.shown_value, good.value)
            for other in texts.get(place.path_in_scope, [])
        )
    ]
    if not lost:
        first = known[0]
        return Finding(Cause.SAME_PLACE, first, texts[first.path_in_scope][0])
    place = lost[0]
    successor = _successor(place, bad_scope, good.value)
    if successor is not None:
        return Finding(Cause.MOVED, place, successor)
    at_place = [each for each in texts.get(place.path_in_scope, []) if each.shown_value]
    if at_place:
        return Finding(Cause.OTHER_TEXT, place, at_place[0])
    return Finding(Cause.GONE, place)


def _successor(place: Place, bad_scope: Node, value: Any) -> Place | None:
    """An element that took the role of the old one, if there is one.

    It is new, it has the same tag and the same parent, and its text fits.
    """
    if place.node.is_code or place.node is place.scope:
        return None
    assert place.node.parent is not None
    old = {node.label for node in place.node.parent.children}
    parents = [node.label for node in place.node.path(place.scope)[:-1]]
    tag = _tag(place.node)
    for node in bad_scope.walk():
        if node is bad_scope or _tag(node) != tag or node.is_code:
            continue
        if node.label in old:
            continue
        if [each.label for each in node.path(bad_scope)[:-1]] != parents:
            continue
        candidate = Place(node, bad_scope, place.attribute)
        if looks_like(candidate.shown_value, place.shown_value, value):
            return candidate
    return None


def _tag(node: Node) -> str:
    # The name of a JSON key is all it has, so a new key can have the old role.
    if node.label.startswith('"'):
        return '"'
    return node.label.partition("[")[0].partition("#")[0].partition(".")[0]


def _has_error_status(good: Example, bad: Example) -> bool:
    return bool(bad.page["status"] >= 400 and bad.page["status"] != good.page["status"])


def _common_names(good: Node, bad: Node) -> float:
    """The share of the names in the good page that the bad one has too."""
    good_names = {node.label for node in good.walk()} - COMMON_TAGS
    bad_names = {node.label for node in bad.walk()} - COMMON_TAGS
    is_json = good.label == "$"
    if len(good_names) < FEW_NAMES and not is_json:
        good_names, bad_names = (
            {_tag(node) for node in tree.walk()} - COMMON_TAGS for tree in (good, bad)
        )
    if not good_names:
        return 1.0
    return len(good_names & bad_names) / len(good_names)
