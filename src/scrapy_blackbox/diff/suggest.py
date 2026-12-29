"""Suggests a selector for a value that has moved, and tries it on the saved pages.

A selector that only fits one page is of no use, so each candidate has to work on other
pages with the same problem too. If none does, there is no suggestion.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from parsel import Selector

from scrapy_blackbox.diff.examples import Example
from scrapy_blackbox.diff.scope import find_scope
from scrapy_blackbox.diff.search import (
    Place,
    find_value,
    is_value,
    looks_like,
    words_of,
)
from scrapy_blackbox.diff.tree import Node, one_space, parse

# A suggestion must work on at least this share of the pages.
MIN_SHARE = 0.8

# With so many pages it is no coincidence that all have the same text, such as "Buy".
MANY_PAGES = 3

MAX_ANCESTORS = 4
MAX_CANDIDATES = 60
MAX_LABEL_LENGTH = 40

# Attributes that say what an element is, better than its look does
MEANINGFUL_ATTRIBUTES = ("itemprop", "property", "data-testid", "name")

_NAME = re.compile(r"-?[A-Za-z_][\w-]*")

# Made by a tool, so the next version of the site has others.
_GENERATED = re.compile(
    r"^(css|sc|jss|emotion|svelte|makeStyles|Mui)-?\w*\d|__\w{5,}$|^[a-z]{1,2}\d\w*$"
    r"|(?=\w*\d)(?=\w*[a-z])(?=\w*[A-Z])\w{6,}$"
)

# These say how an element looks, and many others have them too.
_LAYOUT = re.compile(
    r"^(col|row|container|wrapper|inner|content|[mp][tblrxyse]?|text|bg|fs|fw|font|d|w|h"
    r"|flex|grid|btn|button|active|left|right|center|small|large|bold|clearfix)(-|$)"
)


@dataclass(frozen=True, slots=True)
class Query:
    """Something that a callback can use to get the value."""

    # The name of the method: css, xpath or jmespath
    method: str
    text: str
    # For a value that is spread over several elements, such as "<b>45</b>.17"
    is_joined: bool = False

    @property
    def code(self) -> str:
        quote = "'" if '"' in self.text and "'" not in self.text else '"'
        text = self.text if quote == "'" else self.text.replace('"', '\\"')
        joined = '.xpath("string()")' if self.is_joined else ""
        return f"{self.method}({quote}{text}{quote}){joined}.get()"

    def run(self, page: _Page) -> str:
        """The value that it finds in the page, or an empty text."""
        if self.method == "jmespath":
            source = Selector(text=page.example.body or "", type="json")
        else:
            source = Selector(root=page.scope.element, type=page.kind)
        try:
            found = getattr(source, self.method)(self.text)
            if self.is_joined:
                found = found.xpath("string()")
            value = found.get()
        except ValueError:
            return ""
        return "" if value is None else one_space(str(value))


@dataclass(frozen=True, slots=True)
class Suggestion:
    query: Query
    # Whether the query belongs into the loop over the items of the page
    is_in_item: bool
    # For how many items without the field it finds a value, and how many were tried. An
    # item is a whole page, or a part of a list.
    n_found: int
    n_tried: int
    # For how many of them an earlier run shows that it is the right one
    n_confirmed: int
    # The same for items of this run that have the field, because a site can have an old
    # and a new form of its pages at the same time.
    n_found_in_good: int = 0
    n_good: int = 0


@dataclass(frozen=True, slots=True)
class _Page:
    """The part of a saved page with one item, and what a query should find there."""

    example: Example
    scope: Node
    kind: str
    # What an earlier run or the callback found, if the page still shows it
    expected: Any = None


def suggest(
    place: Place,
    bad: Example,
    others: Iterable[tuple[Example, Any]],
    good: Iterable[Example],
    *,
    is_confirmed: bool,
) -> Suggestion | None:
    """The best way to get the value at this place of the bad page.

    ``others`` are more items without the field, each with the value that an earlier run
    knows, or None. ``good`` are items of the same run that have it. ``is_confirmed`` is
    whether an earlier run had the value at the place.
    """
    shown = place.shown_value
    first = _Page(bad, place.scope, _kind(bad))
    # The value itself is known, because it was found at this place.
    queries = [
        query
        for query in _candidates(place, bad)
        if (found := query.run(first)) and _is_same_text(found, shown)
    ]
    if not queries:
        return None
    trees: Trees = {}
    pages = [p for each, value in others if (p := _load(each, value, trees))]
    best: tuple[int, Query, int] | None = None
    for query in queries:
        texts = [query.run(page) for page in pages]
        n_found = sum(map(_is_right, texts, pages, [shown] * len(pages)))
        is_always_same = len({*texts, one_space(shown)}) == 1
        if len(pages) >= MANY_PAGES and is_always_same:
            continue
        if best is None or n_found > best[0]:
            n_confirmed = sum(
                page.expected is not None and is_value(text, page.expected)
                for text, page in zip(texts, pages, strict=True)
            )
            best = n_found, query, n_confirmed
    if best is None or best[0] < MIN_SHARE * len(pages):
        return None
    n_found, query, n_confirmed = best
    good_pages = [p for each in good if (p := _load(each, each.value, trees))]
    return Suggestion(
        query,
        is_in_item=bool(bad.neighbours),
        n_found=n_found + 1,
        n_tried=len(pages) + 1,
        n_confirmed=n_confirmed + is_confirmed,
        n_found_in_good=sum(
            _is_right(query.run(page), page, shown) for page in good_pages
        ),
        n_good=len(good_pages),
    )


# The parsed pages, because a list has many items
Trees = dict[tuple[str, int], Node | None]


def _load(example: Example, value: Any, trees: Trees) -> _Page | None:
    """The page, if it can be read and the part of the item is clear."""
    if example.body is None:
        return None
    key = (example.run.id, example.page["id"])
    if key not in trees:
        trees[key] = parse(example.body, example.page["response_class"])
    tree = trees[key]
    scope = None if tree is None else find_scope(tree, example)
    if scope is None:
        return None
    is_shown = find_value(scope, value, example.field, example.page["url"])
    return _Page(example, scope, _kind(example), value if is_shown else None)


def _kind(example: Example) -> str:
    return "xml" if example.page["response_class"] == "XmlResponse" else "html"


def _is_right(text: str, page: _Page, example_text: str) -> bool:
    if page.expected is not None:
        return is_value(text, page.expected)
    return looks_like(text, example_text)


def _is_same_text(found: str, shown: str) -> bool:
    """The text of a place can end early, or have other parts around the value."""
    shown = one_space(shown)
    return bool(shown) and (found == shown or found.startswith(shown))


# Ways to name a place


def _candidates(place: Place, bad: Example) -> Iterator[Query]:
    """Possible queries, the ones that will probably work longest first."""
    if place.node.element is None:
        if not bad.neighbours:
            yield Query("jmespath", _json_path(place.node))
        return
    words = words_of(bad.field)
    selectors = sorted(set(_selectors(place)), key=lambda each: _rank(each, words))
    by_label = _by_label(place, is_in_item=bool(bad.neighbours))
    if _has_good_name(place.node):
        yield from _with_ending(selectors, place)
        yield from by_label
    else:
        # The label of a value says more than its position in a table.
        yield from by_label
        yield from _with_ending(selectors, place)


def _has_good_name(node: Node) -> bool:
    return any(
        name.startswith(("[", ".", "#")) and not _LAYOUT.match(name[1:])
        for name in _names(node)
    )


def _with_ending(selectors: list[str], place: Place) -> Iterator[Query]:
    for selector in selectors[:MAX_CANDIDATES]:
        if place.attribute is not None:
            yield Query("css", f"{selector}::attr({place.attribute})")
        else:
            yield Query("css", f"{selector}::text")
            yield Query("css", selector, is_joined=True)


def _selectors(place: Place) -> Iterator[str]:
    own = _names(place.node)
    yield from own
    tag = _tag(place.node)
    ancestors = place.node.path(place.scope)[-2::-1][:MAX_ANCESTORS]
    for distance, ancestor in enumerate(ancestors):
        for name in _names(ancestor):
            yield from (f"{name} {each}" for each in own)
            if distance == 0:
                yield f"{name} > {tag}"
            yield f"{name} {tag}"


def _names(node: Node) -> list[str]:
    """Selectors for an element by its own attributes."""
    tag = _tag(node)
    names = [
        f'[{name}="{value}"]'
        for name in MEANINGFUL_ATTRIBUTES
        if (value := node.attributes.get(name)) and re.fullmatch(r"[\w:.-]+", value)
    ]
    for name in dict.fromkeys(node.attributes.get("class", "").split()):
        if _NAME.fullmatch(name) and not _GENERATED.search(name):
            names += [f".{name}", f"{tag}.{name}"]
    identifier = node.attributes.get("id", "")
    # An id with a number is mostly that of a single product.
    if _NAME.fullmatch(identifier) and not re.search(r"\d", identifier):
        names.append(f"#{identifier}")
    return names


def _rank(selector: str, words: list[str]) -> tuple[int, bool, bool, int, str]:
    parts = selector.replace(">", " ").split()
    names = [name for part in parts for name in re.findall(r"[.#]([\w-]+)", part)]
    last = parts[-1].casefold()
    return (
        sum(bool(_LAYOUT.match(name)) for name in names),
        not any(word in last for word in words),
        not last.startswith("["),
        # Short ones break less often, but one without a name of its own says little.
        len(parts) * 2 + (not re.search(r"[.#\[]", last)) + last.count("."),
        selector,
    )


def _by_label(place: Place, *, is_in_item: bool) -> Iterator[Query]:
    """Tables and lists of facts name each value in the element before it."""
    parent = place.node.parent
    if parent is None or place.attribute is not None:
        return
    number = next(n for n, node in enumerate(parent.children) if node is place.node)
    before = parent.children[number - 1] if number else None
    if before is None:
        return
    label = before.full_text
    has_label = 0 < len(label) <= MAX_LABEL_LENGTH and not re.search(r'[\d"]', label)
    if has_label:
        start = ".//" if is_in_item else "//"
        path = (
            f'{start}{_tag(before)}[normalize-space()="{label}"]'
            f"/following-sibling::{_tag(place.node)}[1]"
        )
        yield Query("xpath", f"{path}/text()")
        yield Query("xpath", path, is_joined=True)


def _tag(node: Node) -> str:
    return str(node.element.tag).rpartition("}")[2]


def _json_path(node: Node) -> str:
    path = ""
    for each in node.path()[1:]:
        if each.label == "[]":
            assert each.parent is not None
            number = next(n for n, c in enumerate(each.parent.children) if c is each)
            path += f"[{number}]"
            continue
        name = each.label[1:-1]
        shown = name if re.fullmatch(r"[A-Za-z_]\w*", name) else json.dumps(name)
        path += f".{shown}" if path else shown
    return path
