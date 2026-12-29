"""Finds the place of a scraped value in a page."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import pairwise
from typing import Any
from urllib.parse import urljoin

from scrapy_blackbox.diff.tree import Node, one_space
from scrapy_blackbox.text import without_tags

# The start of a long text is enough to find it.
MAX_SEARCH_LENGTH = 80

# Shorter values are in many places by coincidence, so all of the text must fit.
MIN_LENGTH_IN_TEXT = 3

LINK_ATTRIBUTES = ("href", "src", "content", "data-src")

# A text of this length is never somewhere by coincidence, also if it ends in the
# middle of a word.
LONG_TEXT = 40

# Languages that are written without spaces have their characters after this one.
LAST_WITH_SPACES = "\u2e7f"

# What a number can have next to it, such as "EUR", and still look like a price.
MAX_LETTERS_AROUND_NUMBER = 4

# With more letters for each digit a value is a name, such as "The Hunger Games #1", and
# no number or date, such as "£1.50 per month" or "1 December 2026".
MAX_LETTERS_PER_DIGIT = 3

# A number at the start can have a longer unit, such as "5 stars".
MAX_LETTERS_OF_UNIT = 6

# A price that is no longer valid: "old-price", "priceWas", "compare-at-price", "was"
_CROSSED_OUT_TAGS = ("s", "del", "strike")
_CROSSED_OUT_WORDS = {"was", "old", "rrp", "msrp", "strike", "crossed", "before"}
_CROSSED_OUT_WORDS |= {"original", "previous"}
# These only mean it together, since a "price-list" is something else.
_CROSSED_OUT_PAIRS = {("compare", "at"), ("list", "price"), ("line", "through")}
_PRICE_WORDS = {"price", "amount", "cost", "value"}
_WORDS_AROUND_PRICE = _PRICE_WORDS | {"at", "out", "through", "product", "item"}
# What a name can say about the element of a price: "old-price-label"
_WORDS_FOR_ELEMENTS = {"label", "text", "tag", "display"}
# These often hold the new price too, so they only count for the element itself.
_WORDS_FOR_CONTAINERS = {"wrapper", "box", "container"}
# A field such as "price_before_tax" is about the price of today.
_WORDS_FOR_COSTS_ON_TOP = {"tax", "taxes", "vat", "shipping"}
# Names without a sign between their words: "oldprice", "pricewas"
_JOINED_OLD_PRICE = re.compile(
    r"(old|was|original|previous|before)(price|amount|cost)"
    r"|(price|amount|cost)(old|was|original|previous|before)"
)
# With one of these a text is a price, whatever is around the number.
_CURRENCY = re.compile(r"[£$€¥₹]|\b(EUR|USD|GBP)\b")

# These often repeat the name of the page.
_NAVIGATION = re.compile(r"(nav|footer)\b|.*\bbreadcrumb", re.IGNORECASE)

# Fields that are mostly in the main heading
HEADINGS = {"title", "name", "headline", "heading"}

_NUMBER = re.compile(r"\d[\d.,'\s]*")
_PRICE = re.compile(r"\D{1,4}?(\d[\d.,]*\d)|(\d[\d.,]*\d)\D{1,4}")
# The names of attributes in a label say nothing about the value, such as [name="x"].
_ATTRIBUTE_NAME = re.compile(r"\[[\w-]+=")


@dataclass(frozen=True, slots=True)
class Place:
    """A node with a value, and how it was found there."""

    node: Node
    # The part of the page that belongs to the item
    scope: Node
    # The attribute that holds the value, if it is not in the text
    attribute: str | None = None
    # Whether the value is all of the text
    is_exact: bool = False

    @property
    def path(self) -> list[str]:
        """The way from the root of the page, for people."""
        return self._labels(self.node.path())

    @property
    def path_in_scope(self) -> tuple[str, ...]:
        """The way inside of the item. It is the same for the items of a list."""
        return tuple(self._labels(self.node.path(self.scope)))

    @property
    def shown_value(self) -> str:
        if self.attribute:
            return self.node.attributes.get(self.attribute, "")
        return self.node.full_text

    def _labels(self, nodes: list[Node]) -> list[str]:
        labels = [node.label for node in nodes]
        return [*labels, f"@{self.attribute}"] if self.attribute else labels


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
    text = one_space(str(value))
    text = text[:MAX_SEARCH_LENGTH].rstrip()
    texts = [text] if text else []
    if re.fullmatch(r"\d+\.\d+", text):
        # The spider cleaned it, for example from "1,234.50".
        texts += _number_spellings(float(text))
    elif (price := _PRICE.fullmatch(text)) is not None:
        # A script often has the same price without its currency.
        texts.append(price[1] or price[2])
    return texts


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


def find_value(scope: Node, value: Any, field: str, page_url: str) -> list[Place]:
    """The places of a value, the most likely one first."""
    texts = [text.casefold() for text in spellings(value)]
    if not texts:
        return []
    long_enough = [text for text in texts if len(text) >= MIN_LENGTH_IN_TEXT]
    address = str(without_tags(value))
    is_address = address.startswith(("http://", "https://"))

    def fits(text: str) -> bool | None:
        """True if it is the value, False if it contains it, None if not."""
        text = text.casefold()
        if text in texts:
            return True
        return False if any(_contains(text, each) for each in long_enough) else None

    places = []
    for node in scope.walk():
        if (is_exact := _fit_of_text(node, fits)) is not None:
            places.append(Place(node, scope, is_exact=is_exact))
        for name, text in node.attributes.items():
            if fits(one_space(text)) or (
                is_address and _leads_to(name, text, address, page_url)
            ):
                places.append(Place(node, scope, name, is_exact=True))
    return sorted(places, key=lambda place: rank(place, field))


def only_exact(places: list[Place]) -> list[Place]:
    """Leave out longer texts that contain the value, if others are just the value."""
    exact = [place for place in places if place.is_exact and not place.node.is_code]
    return exact or places


def rank(place: Place, field: str) -> tuple[bool, ...]:
    """Spiders mostly read elements of the page itself, named like the field."""
    label = _ATTRIBUTE_NAME.sub("[", place.node.label.casefold())
    words = words_of(field)
    is_heading = (
        place.is_exact
        and place.node.label.startswith("h1")
        and bool(HEADINGS & set(words))
    )
    return (
        place.node.is_code,
        is_crossed_out(place, field),
        any(node.label == "head" for node in place.node.path()),
        not (is_heading or any(word in label for word in words)),
        any(_NAVIGATION.match(node.label) for node in place.node.path(place.scope)),
        not place.is_exact,
        place.attribute is not None,
    )


def is_crossed_out(place: Place, field: str) -> bool:
    """Whether the page shows it as something old, such as the price before a sale.

    Not if the field itself is about that, such as ``old_price``.
    """
    words = set(_words_of_name(field))
    if words & _WORDS_FOR_COSTS_ON_TOP:
        words.discard("before")
    if words & _CROSSED_OUT_WORDS:
        return False
    nodes = place.node.path(place.scope)
    has_tag = any(re.split(r"[.#\[]", n.label)[0] in _CROSSED_OUT_TAGS for n in nodes)
    # Empty if the value is directly in the outermost element of its item.
    names = [re.findall(r"[.#]([\w-]+)", node.label) for node in nodes]
    own = [name for each in names[-1:] for name in each]
    near = [name for each in names[-2:] for name in each]
    far = [name for each in names[:-2] for name in each]
    return (
        has_tag
        or any(map(_is_name_of_old_price, near))
        or any(_is_name_of_old_price(name, is_own=True) for name in own)
        # Further outside, a name like "before" alone is about something else.
        or any(_is_name_of_old_price(name, needs_price=True) for name in far)
    )


def _is_name_of_old_price(
    name: str, *, needs_price: bool = False, is_own: bool = False
) -> bool:
    """Whether a name is that of an old price.

    ``is_own`` says that it belongs to the element with the value, not to one around it.
    """
    words = _words_of_name(name)
    if not _CROSSED_OUT_PAIRS.isdisjoint(pairwise(words)):
        return True
    different = set(words)
    if not different.isdisjoint(_PRICE_WORDS):
        different -= _WORDS_FOR_ELEMENTS
        different -= _WORDS_FOR_CONTAINERS if is_own else set()
    others = different - _CROSSED_OUT_WORDS
    return (
        len(others) < len(different)
        # "old-town" is no price.
        and others <= _WORDS_AROUND_PRICE
        and (not needs_price or not others.isdisjoint(_PRICE_WORDS))
    )


def _words_of_name(name: str) -> list[str]:
    """The words in names such as "old-price", "oldPrice" and "oldprice"."""
    words: list[str] = []
    for found in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", name):
        word = found.casefold()
        match = _JOINED_OLD_PRICE.fullmatch(word)
        words += filter(None, match.groups()) if match else [word]
    return words


def words_of(field: str) -> list[str]:
    return [word for word in re.split(r"[\W_]+", field.casefold()) if word]


def equals_value(text: str, value: Any, page_url: str) -> bool:
    """Whether a text is an encoded value of an item, or a relative link to it."""
    whole = str(without_tags(value))
    return (
        text.casefold() == one_space(whole).casefold()
        or text.casefold() in map(str.casefold, _short_spellings(value))
        or (
            whole.startswith(("http://", "https://"))
            and _leads_to(LINK_ATTRIBUTES[0], text, whole, page_url)
        )
    )


def has_value(text: str, value: Any) -> bool:
    """Whether a text contains an encoded value of an item, and more."""
    text, whole = text.casefold(), one_space(str(without_tags(value))).casefold()
    if len(whole) > MAX_SEARCH_LENGTH:
        return whole in text
    return any(
        len(each) >= MIN_LENGTH_IN_TEXT and _contains(text, each)
        for each in map(str.casefold, _short_spellings(value))
    )


def _short_spellings(value: Any) -> list[str]:
    """Without the start of a long text, which is not the value itself."""
    return [each for each in spellings(value) if len(each) < MAX_SEARCH_LENGTH]


def looks_like(text: str, example: str, value: Any) -> bool:
    """Whether a text can be another value of the same kind.

    ``example`` is the text of a page that has the ``value``. Any text can be a name.
    But a price has a number, and hardly anything else than the example.
    """
    if not text:
        return False
    if not _is_number(next(iter(spellings(value)), example)):
        return True
    return _NUMBER.search(text) is not None and (
        _count_letters(text) <= _count_letters(example) + MAX_LETTERS_AROUND_NUMBER
    )


def _is_number(text: str) -> bool:
    """Whether a value is mostly a number, a price or a date."""
    n_digits, n_letters = sum(map(str.isdigit, text)), _count_letters(text)
    starts_with_number = re.match(r"\W*\d", text) is not None
    return n_digits > 0 and (
        _CURRENCY.search(text) is not None
        or n_letters <= n_digits * MAX_LETTERS_PER_DIGIT
        or (starts_with_number and n_letters <= MAX_LETTERS_OF_UNIT)
    )


def _count_letters(text: str) -> int:
    return sum(map(str.isalpha, text))


def _fit_of_text(node: Node, fits: Callable[[str], bool | None]) -> bool | None:
    fit = fits(node.text)
    if fit is not None or node.is_code:
        return fit
    fit = fits(node.full_text)
    if fit is None or any(fits(child.full_text) is not None for child in node.children):
        # Without the value, or a child is the better place.
        return None
    return fit


def _leads_to(name: str, link: str, address: str, page_url: str) -> bool:
    """Whether a link in the page leads to a complete address."""
    if name not in LINK_ATTRIBUTES or not link.strip():
        return False
    try:
        return urljoin(page_url, link.strip()) == address
    except ValueError:
        return False


def _contains(text: str, part: str) -> bool:
    """Whether the part is there, and not only as a piece of a word or number."""
    if len(part) >= LONG_TEXT:
        return part in text
    start = text.find(part)
    while start >= 0:
        end = start + len(part)
        if not (
            _is_in_word(text[max(0, start - 1) : start] or " ", part[0])
            or _is_in_word(part[-1], text[end : end + 1] or " ")
        ):
            return True
        start = text.find(part, start + 1)
    return False


def _is_in_word(first: str, second: str) -> bool:
    """Whether two characters next to each other are in the same word."""
    return all(c.isalnum() and c <= LAST_WITH_SPACES for c in (first, second))


def places_like(scope: Node, others: Iterable[Place]) -> list[Place]:
    """The places in another page that a selector for one of these would find."""
    wanted = {place.path_in_scope: place for place in others}
    labels = {place.node.label for place in others}
    found = []
    for node in scope.walk():
        if node.label not in labels:
            continue
        for attribute in {place.attribute for place in wanted.values()}:
            place = Place(node, scope, attribute)
            if place.path_in_scope in wanted:
                found.append(place)
    return found
