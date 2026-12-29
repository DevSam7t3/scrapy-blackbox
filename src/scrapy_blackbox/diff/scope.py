"""Finds the part of a page that belongs to one item of a list."""

from __future__ import annotations

from typing import Any

from scrapy_blackbox.codec import is_empty
from scrapy_blackbox.diff.examples import Example
from scrapy_blackbox.diff.search import Place, find_value
from scrapy_blackbox.diff.tree import Node

# How many places of a value are tried.
MAX_PLACES = 3


def is_in_same_element(
    good: Place, good_item: Example, bad: Place, item: Example
) -> bool:
    """Whether the loop of a spider can still reach the value of an item.

    The loop goes over elements that have all values, such as ``li.card`` with a name
    and a price. If ``li.card`` is still there, but the price is outside of it now, the
    loop does not reach it. If it has another name now, nobody knows.
    """
    for name, value in good_item.data.items():
        now = item.data.get(name)
        if name == good_item.field or is_empty(value) or is_empty(now):
            continue
        if (before := _around(good, value, name, good_item)) is not None:
            same = {id(n) for n in bad.scope.walk() if n.label == before.label}
            return not same or any(id(node) in same for node in bad.node.path())
    return True


def _around(place: Place, value: Any, name: str, example: Example) -> Node | None:
    """The nearest element with the place and another value of the item."""
    others = find_value(place.scope, value, name, example.page["url"])
    if not others:
        return None
    outside = {id(node) for node in others[0].node.path()}
    return next(n for n in reversed(place.node.path()) if id(n) in outside)


def find_scope(tree: Node, example: Example) -> Node | None:
    """The whole page for a single item, or else the element around the item.

    It is the largest element that has a value of this item, such as its name, but not
    that of its neighbours. None if there is no such element.
    """
    if not example.neighbours:
        return tree
    for name, value in example.data.items():
        others = [data.get(name) for data in example.neighbours]
        if name == example.field or is_empty(value) or value in others:
            continue
        url = example.page["url"]
        forbidden = {
            id(node)
            for other in others
            if not is_empty(other)
            for place in find_value(tree, other, name, url)
            for node in place.node.path()
        }
        if not forbidden:
            continue
        for place in find_value(tree, value, name, url)[:MAX_PLACES]:
            node = place.node
            if id(node) in forbidden or node.is_code:
                continue
            while node.parent is not None and id(node.parent) not in forbidden:
                node = node.parent
            return node
    return None
