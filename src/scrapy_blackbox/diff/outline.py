"""Compares the structure of two pages around one place."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from difflib import SequenceMatcher

from scrapy_blackbox.diff.search import Place
from scrapy_blackbox.diff.tree import Node

# How many equal lines are shown around a difference.
CONTEXT = 3

# Comparing takes long with more lines, and nobody reads them.
MAX_LINES_COMPARED = 1500
MAX_LINES_SHOWN = 25

# A page can be nested very deeply, and each level is compared again.
MAX_LEVELS = 30


@dataclass(frozen=True, slots=True)
class Line:
    # "-" is only in the good page, "+" only in the bad one, and " " in both.
    sign: str
    text: str
    # Whether the value is here
    is_value: bool = False


def compare_around(
    good: Place, bad_scope: Node, bad: Place | None = None
) -> tuple[list[str], list[Line]]:
    """The path of the nearest element that is different inside, and what differs.

    ``bad`` is the place in the other page that has the value now, if there is one. No
    lines mean that the structure is the same.
    """
    values = {id(place.node) for place in (good, bad) if place is not None}
    pairs = [*_surroundings(good, bad)[:MAX_LEVELS], (good.scope, bad_scope)]
    for surroundings, partner in pairs:
        good_lines = _outline(surroundings, good.node)
        bad_lines = _outline(partner, bad.node if bad is not None else None)
        if _keys(good_lines) != _keys(bad_lines):
            lines = _differences(good_lines, bad_lines, values)
            return [node.label for node in surroundings.path()], lines
    return [node.label for node in good.scope.path()], []


def _surroundings(good: Place, bad: Place | None) -> list[tuple[Node, Node]]:
    """Elements around the value with the same name in both pages, the nearest first."""
    if bad is None:
        return []
    pairs = []
    partners = bad.node.path(bad.scope)[-2::-1]
    for node in good.node.path(good.scope)[-2::-1]:
        for number, partner in enumerate(partners):
            if partner.label == node.label:
                pairs.append((node, partner))
                # Only what is further outside can surround the next one.
                partners = partners[number + 1 :]
                break
    return pairs


def _outline(top: Node, value: Node | None) -> list[tuple[int, Node]]:
    """The elements in ``top`` with their depth, without those inside of code.

    Of a very large element only the part around the value.
    """
    lines: list[tuple[int, Node]] = []
    middle = 0
    waiting = [(0, top)]
    while waiting:
        depth, node = waiting.pop()
        if node is value:
            middle = len(lines)
        lines.append((depth, node))
        if not node.is_code:
            waiting += [(depth + 1, child) for child in reversed(node.children)]
    start = max(0, middle - MAX_LINES_COMPARED // 2)
    return lines[start : start + MAX_LINES_COMPARED]


def _keys(lines: list[tuple[int, Node]]) -> list[tuple[int, str]]:
    return [(depth, node.label) for depth, node in lines]


def _differences(
    good: list[tuple[int, Node]], bad: list[tuple[int, Node]], values: set[int]
) -> list[Line]:
    def line(sign: str, entry: tuple[int, Node]) -> Line:
        depth, node = entry
        return Line(sign, "  " * depth + node.label, id(node) in values)

    matcher = SequenceMatcher(None, _keys(good), _keys(bad), autojunk=False)
    lines: list[Line] = []
    for group in matcher.get_grouped_opcodes(CONTEXT):
        if lines:
            lines.append(Line(" ", "..."))
        for kind, good_start, good_end, bad_start, bad_end in group:
            if kind == "equal":
                lines += [line(" ", entry) for entry in good[good_start:good_end]]
            else:
                lines += [line("-", entry) for entry in good[good_start:good_end]]
                lines += [line("+", entry) for entry in bad[bad_start:bad_end]]
    return lines


def shorten_lines(lines: list[Line]) -> Iterator[Line]:
    """Only the lines around the value, if there are too many."""
    if len(lines) <= MAX_LINES_SHOWN:
        yield from lines
        return
    middle = next((n for n, line in enumerate(lines) if line.is_value), 0)
    start = max(0, min(middle - MAX_LINES_SHOWN // 2, len(lines) - MAX_LINES_SHOWN))
    end = start + MAX_LINES_SHOWN
    if start:
        yield Line(" ", f"... {start} more lines")
    yield from lines[start:end]
    if end < len(lines):
        yield Line(" ", f"... {len(lines) - end} more lines")
