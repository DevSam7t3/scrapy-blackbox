"""Finds out why a field is empty on one page, although another page has it."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum

from scrapy_blackbox.diff.examples import Example
from scrapy_blackbox.diff.outline import Line, compare_around
from scrapy_blackbox.diff.search import Place, find_similar, find_value
from scrapy_blackbox.diff.tree import Node, parse, title

# A page that is so much smaller is hardly the same kind of page.
MUCH_SMALLER = 4


class Cause(StrEnum):
    """The likely reason. It is never certain."""

    MOVED = "moved"
    SAME_PLACE = "same_place"
    IN_CODE = "in_code"
    OTHER_PAGE = "other_page"
    GONE = "gone"
    # The value cannot be found where it should be, so nothing can be said.
    UNKNOWN = "unknown"
    NO_BODY = "no_body"


@dataclass(frozen=True, slots=True)
class Comparison:
    good: Example
    bad: Example
    # Whether both are the same page, in different runs
    is_same_page: bool
    cause: Cause
    good_title: str = ""
    bad_title: str = ""
    # Where the value is in the good page, and where it or a similar one is in the bad
    good_place: Place | None = None
    bad_place: Place | None = None
    has_same_value: bool = False
    # The element around the value that both pages have, and what differs in it
    surroundings: list[str] = field(default_factory=list)
    lines: list[Line] = field(default_factory=list)


def compare(good: Example, bad: Example, *, is_same_page: bool) -> Comparison:
    good_tree, bad_tree = _tree(good), _tree(bad)
    titles = (title(good_tree), title(bad_tree))
    if bad.body is None:
        return Comparison(good, bad, is_same_page, Cause.NO_BODY, *titles)
    if good_tree is None:
        return Comparison(good, bad, is_same_page, Cause.UNKNOWN, *titles)
    places = find_value(good_tree, good.value, good.field, good.page["url"])
    if not places or bad_tree is None:
        is_other = bad_tree is None or _is_other_page(good, bad, titles, is_same_page)
        cause = Cause.OTHER_PAGE if is_other else Cause.UNKNOWN
        place = places[0] if places else None
        return Comparison(good, bad, is_same_page, cause, *titles, good_place=place)
    good_place = places[0]
    bad_place, has_same_value = _find_in_bad(
        bad_tree, good, good_place, bad, is_same_page=is_same_page
    )
    if bad_place is None:
        is_other = _is_other_page(good, bad, titles, is_same_page)
        cause = Cause.OTHER_PAGE if is_other else Cause.GONE
    elif bad_place.path == good_place.path:
        cause = Cause.SAME_PLACE
    elif bad_place.node.is_code and not good_place.node.is_code:
        cause = Cause.IN_CODE
    else:
        cause = Cause.MOVED
    surroundings, lines = compare_around(
        good_place.node, bad_tree, bad_place.node if bad_place else None
    )
    return Comparison(
        good,
        bad,
        is_same_page,
        cause,
        *titles,
        good_place=good_place,
        bad_place=bad_place,
        has_same_value=has_same_value,
        surroundings=surroundings,
        lines=lines,
    )


def _tree(example: Example) -> Node | None:
    if example.body is None:
        return None
    return parse(example.body, example.page["response_class"])


def _find_in_bad(
    tree: Node, good: Example, good_place: Place, bad: Example, *, is_same_page: bool
) -> tuple[Place | None, bool]:
    """Where the bad page has the value, and whether it is really the same one."""
    # Another product has another price, so its value proves nothing there.
    if is_same_page:
        places = find_value(tree, good.value, good.field, bad.page["url"])
        for place in places:
            if place.path == good_place.path:
                return place, True
        if places:
            return places[0], True
    similar = [
        *_at_same_place(tree, good_place),
        *find_similar(tree, good.value, good.field),
    ]
    return next(iter(similar), None), False


def _at_same_place(tree: Node, good_place: Place) -> Iterator[Place]:
    for node in tree.walk():
        if node.label != good_place.node.label:
            continue
        place = Place(node, good_place.attribute)
        has_attribute = good_place.attribute in (None, *node.attributes)
        if has_attribute and place.path == good_place.path and place.shown_value:
            yield place


def _is_other_page(
    good: Example, bad: Example, titles: tuple[str, str], is_same_page: bool
) -> bool:
    """Whether the bad page looks like another kind of page, such as an error."""
    if bad.page["status"] != good.page["status"]:
        return True
    if (bad.page["body_size"] or 0) * MUCH_SMALLER < (good.page["body_size"] or 0):
        return True
    return is_same_page and titles[0] != titles[1]
