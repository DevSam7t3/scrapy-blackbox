"""Finds selectors for a place in a page, the ones that will last longest first."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from cssselect import SelectorError
from parsel import Selector

from scrapy_blackbox.diff.search import Place, spellings, words_of
from scrapy_blackbox.diff.tree import Node, one_space

MAX_CANDIDATES = 30
MAX_ANCESTORS = 4

# An element with more names than this is styled by a tool, or made to cause trouble.
MAX_NAMES = 8
MAX_NAME_LENGTH = 40
MAX_LABEL_LENGTH = 40

# Attributes that say what an element is, better than its look does
MEANINGFUL_ATTRIBUTES = ("itemprop", "property", "data-testid", "name")

# A page normally has one of these, so they need no other name.
TELLING_TAGS = ("h1", "time", "address")

_NAME = re.compile(r"-?[A-Za-z_][\w-]*")

# How an element looks: "col-md-6", "mt-5", "row". Many others have these too.
_LAYOUT = re.compile(
    r"(font|text|bg|border|rounded|shadow|items|justify|tracking|leading|gap|space)-[\w-]+"
    r"|(col|row|container|wrapper|inner|grid|flex|fs|fw|btn|[mp][tblrxyse]?|[wh]"
    r"|active|left|right|center|small|large|bold|clearfix)(-(xs|sm|md|lg|xl|\d+))*"
)

# Spaces that XPath does not know as such, although people see no difference, like the
# one of "&nbsp;". The code of a query shows them as "\\xa0".
_SPECIAL_SPACE = re.compile(r"[^\S \t\r\n]")

# Made by a tool: "css-1x9k", "Price_price__x7Kd2", "gsTqRw", "e1pl6npa6"
_GENERATED = (
    re.compile(r"(css|sc|jss|emotion|svelte)-.*"),
    re.compile(r".*__\w*[\dA-Z]\w*"),
    re.compile(r"[^aeiouAEIOU_-]{5,8}"),
    re.compile(r"(?=.*\d[a-z]+\d)[a-z\d]{6,}"),
)


@dataclass(frozen=True, slots=True)
class Query:
    """Something that a callback can use to get the value."""

    # The name of the method: css, xpath or jmespath
    method: str
    text: str
    # For a value that is spread over several elements, such as "<b>45</b>.17"
    is_joined: bool = False
    # Whether it names the element or its label, and not only its position
    is_named: bool = True

    @property
    def code(self) -> str:
        # The text has names from the page, so only Python may decide how to quote it.
        literal = repr(self.text)
        if literal.startswith("'") and '"' not in literal and "\\" not in literal:
            literal = f'"{self.text}"'
        joined = '.xpath("string()")' if self.is_joined else ""
        return f"{self.method}({literal}){joined}.get()"

    def run(self, source: Selector) -> str:
        """The text that it finds first, or an empty one."""
        try:
            found: Any = getattr(source, self.method)(self.text)
        except (ValueError, SelectorError):
            # Names of elements and attributes can be anything.
            return ""
        if self.is_joined:
            found = found.xpath("string()")
        value = found.get()
        return "" if value is None else one_space(str(value))


def candidates(
    place: Place, field: str, data: dict[str, Any], *, is_in_item: bool
) -> Iterator[Query]:
    """Queries for the place. ``data`` are the values of its item."""
    if place.node.element is not None:
        found = _html_queries(place, field, data, is_in_item=is_in_item)
    else:
        # The path in the whole page would be of no use in a loop.
        found = iter(()) if is_in_item else _json_queries(place)
    for query in found:
        # What cannot be printed cannot be copied.
        text = _SPECIAL_SPACE.sub("_", query.text)
        if text.isprintable() and one_space(text) == text:
            yield query


def _html_queries(
    place: Place, field: str, data: dict[str, Any], *, is_in_item: bool
) -> Iterator[Query]:
    words = words_of(field)
    selectors = sorted(set(_selectors(place)), key=lambda each: _rank(each, words))
    by_name = _with_ending(selectors[:MAX_CANDIDATES], place)
    by_label = _by_label(place, data, is_in_item=is_in_item)
    has_good_name = any(_is_good(name) for name in _names(place.node))
    # The label of a value says more than its position in a table.
    order = (by_name, by_label) if has_good_name else (by_label, by_name)
    for queries in order:
        yield from queries


def _with_ending(selectors: list[str], place: Place) -> Iterator[Query]:
    for selector in selectors:
        last = selector.split()[-1]
        has_name = re.search(r"[.#\[]", last) is not None and _is_good(last)
        is_named = last in TELLING_TAGS or has_name
        if place.attribute is None:
            yield Query("css", f"{selector}::text", is_named=is_named)
            yield Query("css", selector, is_joined=True, is_named=is_named)
        elif _NAME.fullmatch(place.attribute):
            text = f"{selector}::attr({place.attribute})"
            yield Query("css", text, is_named=is_named)


def _selectors(place: Place) -> Iterator[str]:
    own = _names(place.node)
    yield from own
    tag = _tag(place.node)
    if not _NAME.fullmatch(tag):
        return
    if tag in TELLING_TAGS or _is_xml(place.node):
        yield tag
    ancestors = place.node.path(place.scope)[-2::-1][:MAX_ANCESTORS]
    for distance, ancestor in enumerate(ancestors):
        for name in _names(ancestor):
            yield from (f"{name} {each}" for each in own)
            yield f"{name} > {tag}" if distance == 0 else f"{name} {tag}"


def _names(node: Node) -> list[str]:
    """Selectors for an element by its own attributes."""
    tag = _tag(node)
    prefix = tag if _NAME.fullmatch(tag) else ""
    names = [
        f'[{name}="{value}"]'
        for name in MEANINGFUL_ATTRIBUTES
        if (value := node.attributes.get(name))
        and re.fullmatch(r"[\w:.-]+", value)
        and _can_last(value)
    ]
    classes = node.attributes.get("class", "").split()
    # styled-components adds a second name without any meaning.
    is_styled = any(name.startswith("sc-") for name in classes)
    for name in dict.fromkeys(classes[:MAX_NAMES]):
        if _NAME.fullmatch(name) and _can_last(name):
            is_unclear = is_styled and "-" not in name and name.lower() != name
            if not is_unclear:
                names += [f".{name}", f"{prefix}.{name}"] if prefix else [f".{name}"]
    identifier = node.attributes.get("id", "")
    if _NAME.fullmatch(identifier) and _can_last(identifier):
        names.append(f"#{identifier}")
    return names


def _can_last(name: str) -> bool:
    """Whether another page, or the next version of the site, can have this name."""
    return (
        len(name) <= MAX_NAME_LENGTH
        # The number of a product
        and re.search(r"\d{3}", name) is None
        and not any(pattern.fullmatch(name) for pattern in _GENERATED)
    )


def _is_good(selector: str) -> bool:
    """Whether a name says what the element is, and not only how it looks."""
    if selector.startswith("["):
        return True
    return _LAYOUT.fullmatch(re.split(r"[.#]", selector)[-1]) is None


def _rank(selector: str, words: list[str]) -> tuple[int, bool, bool, int, str]:
    parts = selector.replace(">", " ").split()
    last = re.sub(r"\[[\w-]+=", "[", parts[-1]).casefold()
    return (
        sum(not _is_good(part) for part in parts if re.search(r"[.#]", part)),
        not any(word in last for word in words),
        not last.startswith("["),
        # Short ones break less often, but a tag alone says little.
        len(parts) * 2 + (re.search(r"[.#\[]", last) is None) + last.count("."),
        selector,
    )


def _by_label(
    place: Place, data: dict[str, Any], *, is_in_item: bool
) -> Iterator[Query]:
    """Tables and lists of facts name each value in the element before it."""
    parent = place.node.parent
    if parent is None or place.attribute is not None:
        return
    number = next(n for n, node in enumerate(parent.children) if node is place.node)
    if number == 0:
        return
    before = parent.children[number - 1]
    label = before.full_text
    tags = (_tag(before), _tag(place.node))
    # The name of the product is no label, although it can be before the price.
    values = {one_space(text) for value in data.values() for text in spellings(value)}
    if (
        0 < len(label) <= MAX_LABEL_LENGTH
        and re.search(r'[\d"]', label) is None
        and label not in values
        and all(map(_NAME.fullmatch, tags))
    ):
        start = ".//" if is_in_item else "//"
        text = _xpath_text(before)
        path = f'{start}{tags[0]}[{text}="{label}"]/following-sibling::{tags[1]}[1]'
        yield Query("xpath", f"{path}/text()")
        yield Query("xpath", path, is_joined=True)


def _xpath_text(node: Node) -> str:
    """How XPath gets the text of an element with single spaces."""
    spaces = set(_SPECIAL_SPACE.findall("".join(node.element.itertext())))
    if not spaces:
        return "normalize-space()"
    text = "."
    for space in sorted(spaces):
        text = f'translate({text}, "{space}", " ")'
    return f"normalize-space({text})"


def _json_queries(place: Place) -> Iterator[Query]:
    path = ""
    for node in place.node.path()[1:]:
        assert node.parent is not None
        if node.label == "[]":
            number = next(n for n, c in enumerate(node.parent.children) if c is node)
            path += f"[{number}]"
            continue
        name = node.label[1:-1]
        is_simple = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is not None
        shown = name if is_simple else json.dumps(name, ensure_ascii=False)
        path += f".{shown}" if path else shown
    if path:
        yield Query("jmespath", path)


def _is_xml(node: Node) -> bool:
    return not any(_tag(each) == "html" for each in node.path()[:1])


def _tag(node: Node) -> str:
    return str(node.element.tag).rpartition("}")[2]
