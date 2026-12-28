"""Finds the part of a page that belongs to one item of a list."""

from __future__ import annotations

from scrapy_blackbox.codec import is_empty
from scrapy_blackbox.diff.examples import Example
from scrapy_blackbox.diff.search import find_value
from scrapy_blackbox.diff.tree import Node

# How many places of a value are tried.
MAX_PLACES = 3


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
