"""Finds the place of a scraped value in a page."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

from scrapy_blackbox.diff.tree import Node, one_space
from scrapy_blackbox.text import without_tags

# The start of a long text is enough to find it.
MAX_SEARCH_LENGTH = 80

# Shorter values are in many places by coincidence, so all of the text must fit.
MIN_LENGTH_IN_TEXT = 3

LINK_ATTRIBUTES = ("href", "src", "content", "data-src")


@dataclass(frozen=True, slots=True)
class Place:
    """A node with the value, and how it was found there."""

    node: Node
    # The attribute that holds the value, if it is not in the text
    attribute: str | None = None
    is_exact: bool = False

    @property
    def path(self) -> list[str]:
        labels = [node.label for node in self.node.path()]
        return [*labels, f"@{self.attribute}"] if self.attribute else labels

    @property
    def shown_value(self) -> str:
        if self.attribute:
            return self.node.attributes[self.attribute]
        return self.node.full_text


def spellings(value: Any) -> list[str]:
    """The texts that a page can have for an encoded value of an item."""
    value = without_tags(value)
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        # The first one that says something is enough to find the place.
        return next(filter(None, map(spellings, value)), [])
    if value is None or isinstance(value, bool):
        # A page never has these. The spider made them.
        return []
    if isinstance(value, int | float):
        return _number_spellings(value)
    text = one_space(str(value))[:MAX_SEARCH_LENGTH].strip()
    return [text] if text else []


def _number_spellings(number: float) -> list[str]:
    texts = [str(number), f"{number:,}"]
    if isinstance(number, float):
        texts += [f"{number:.2f}", f"{number:,.2f}"]
        if number.is_integer():
            texts += [str(int(number)), f"{int(number):,}"]
    # Many countries write 1.234,50.
    swapped = str.maketrans(",.", ".,")
    texts += [text.translate(swapped) for text in texts]
    return list(dict.fromkeys(texts))


def find_value(tree: Node, value: Any, field: str, page_url: str) -> list[Place]:
    """The places of a value, the most likely one first."""
    texts = [text.casefold() for text in spellings(value)]
    if not texts:
        return []

    def fits(text: str) -> bool | None:
        """True if it is the value, False if it contains it, None if not."""
        text = text.casefold()
        if any(text == each for each in texts):
            return True
        long_enough = (t for t in texts if len(t) >= MIN_LENGTH_IN_TEXT)
        return False if any(_contains(text, each) for each in long_enough) else None

    places = _find(tree, fits)
    address = str(without_tags(value))
    if urlsplit(address).scheme in ("http", "https"):
        places += _find_link(tree, address, page_url)
    return _most_likely_first(places, field)


def find_similar(tree: Node, value: Any, field: str) -> list[Place]:
    """Places with a text of the same form, such as another price."""
    shapes = [
        re.compile(re.sub(r"\d+", r"\\d+", re.escape(text)), re.IGNORECASE)
        for text in spellings(value)
        # A number alone has no form.
        if re.search(r"\d", text) and re.search(r"[^\d.,\s]", text)
    ]

    def fits(text: str) -> bool | None:
        return True if any(shape.fullmatch(text) for shape in shapes) else None

    return _most_likely_first(_find(tree, fits), field)


def _contains(text: str, part: str) -> bool:
    """Whether the part is there, and not only as a piece of a longer number."""
    start = text.find(part)
    while start >= 0:
        end = start + len(part)
        cuts_start = part[0].isdigit() and text[max(0, start - 1) : start].isdigit()
        cuts_end = part[-1].isdigit() and text[end : end + 1].isdigit()
        if not cuts_start and not cuts_end:
            return True
        start = text.find(part, start + 1)
    return False


def _find(tree: Node, fits: Callable[[str], bool | None]) -> list[Place]:
    places = []
    for node in tree.walk():
        if (is_exact := fits(node.text)) is None and not node.is_code:
            is_exact = fits(node.full_text)
            if is_exact is not None and any(
                fits(child.full_text) is not None for child in node.children
            ):
                # The child is the better place.
                is_exact = None
        if is_exact is not None:
            places.append(Place(node, is_exact=is_exact))
        places += [
            Place(node, name, is_exact=True)
            for name, text in node.attributes.items()
            if fits(one_space(text)) is True
        ]
    return places


def _find_link(tree: Node, address: str, page_url: str) -> list[Place]:
    """Relative links that lead to a complete address."""
    places = []
    for node in tree.walk():
        for name in LINK_ATTRIBUTES:
            try:
                is_same = urljoin(page_url, node.attributes.get(name)) == address
            except ValueError:
                continue
            if is_same and name in node.attributes:
                places.append(Place(node, name, is_exact=True))
    return places


def _most_likely_first(places: Iterable[Place], field: str) -> list[Place]:
    words = [word for word in re.split(r"[\W_]+", field.casefold()) if word]

    def rank(place: Place) -> tuple[bool, bool, bool, bool]:
        label = place.node.label.casefold()
        return (
            place.node.is_code,
            not any(word in label for word in words),
            not place.is_exact,
            place.attribute is not None,
        )

    return sorted(places, key=rank)
