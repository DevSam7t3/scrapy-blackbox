"""Turns Python values into JSON data and back, without pickle.

JSON has no dates, tuples and so on. Those become an object with a type tag,
such as ``{"$type": "date", "value": "2026-12-27"}``. Decoding a value never
imports a module and never runs the constructor of a dataclass or attrs class.
"""

from __future__ import annotations

import json
import sys
from base64 import b64decode, b64encode
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, is_dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from typing import Any

from itemadapter import ItemAdapter
from scrapy.item import Item

from scrapy_blackbox.redact import REDACTED, Redactor

JsonObject = dict[str, Any]

TYPE = "$type"
VALUE = "value"

MAX_DEPTH = 20
MAX_FIELD_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class NotSaved:
    """Stands in a replay for a value that could not be saved."""

    description: str


@dataclass(frozen=True, slots=True)
class EncodedFields:
    """JSON data, and why the original of some fields cannot be restored."""

    data: JsonObject
    losses: dict[str, str] = field(default_factory=dict)


class Encoder:
    """Encodes values, and removes secrets while doing so."""

    def __init__(self, redactor: Redactor) -> None:
        self._redactor = redactor

    def fields(
        self, fields: Mapping[Any, Any], secret_keys: frozenset[str] = frozenset()
    ) -> EncodedFields:
        """Encode each field. ``secret_keys`` must be in lower case."""
        data: JsonObject = {}
        losses: dict[str, str] = {}
        for name, value in fields.items():
            encoding = _Encoding(self._redactor, secret_keys)
            encoded = encoding.encode_field(name, value)
            if type(name) is not str:
                encoding.losses.append("name saved as text")
            name = self._redactor.text(str(name))
            text = json.dumps(encoded)
            if len(text) > MAX_FIELD_BYTES:
                encoded = _cut(text)
                encoding.losses.append("too large")
            data[name] = encoded
            if encoding.losses:
                losses[name] = encoding.losses[0]
        return EncodedFields(data, losses)

    def item(self, item: Any) -> JsonObject:
        """Encode the fields of an item of any supported type.

        Raises ``TypeError`` if it is not an item.
        """
        return self.fields(ItemAdapter(item)).data


class _Encoding:
    """The encoding of one field, with a note of everything that was lost."""

    def __init__(self, redactor: Redactor, secret_keys: frozenset[str]) -> None:
        self._redactor = redactor
        self._secret_keys = secret_keys
        self.losses: list[str] = []

    def encode_field(self, name: Any, value: Any, parents: tuple[int, ...] = ()) -> Any:
        if isinstance(name, str) and name.lower() in self._secret_keys:
            self.losses.append("redacted")
            return REDACTED
        return self.encode(value, parents)

    def encode(self, value: Any, parents: tuple[int, ...] = ()) -> Any:
        """Encode a value. ``parents`` are the ids of the containers around it."""
        value_type = type(value)
        if value is None or value_type in (bool, int, float):
            return value
        if value_type is str:
            return self._text(value)
        if value_type is bytes:
            text = self._text(value.decode("latin-1"))
            return _tag("bytes", b64encode(text.encode("latin-1")).decode("ascii"))
        if value_type in _TO_TEXT:
            return self._simple(value)
        if id(value) in parents:
            return self._lost("not saved, because it contains itself")
        if len(parents) >= MAX_DEPTH:
            return self._lost("not saved, because it is nested too deeply")
        return self._container(value, (*parents, id(value)))

    def _text(self, text: str) -> str:
        cleaned = self._redactor.text(text)
        if cleaned != text:
            self.losses.append("redacted")
        return cleaned

    def _simple(self, value: Any) -> JsonObject:
        zone = getattr(value, "tzinfo", None)
        if zone is not None and type(zone) is not timezone:
            self.losses.append("time zone saved as an offset")
        return _tag(type(value).__name__, _TO_TEXT[type(value)](value))

    def _container(self, value: Any, parents: tuple[int, ...]) -> Any:
        if type(value) is list:
            return [self.encode(element, parents) for element in value]
        if type(value) is dict:
            return self._dict(value, parents)
        if type(value) is tuple:
            return _tag("tuple", [self.encode(element, parents) for element in value])
        if type(value) in (set, frozenset):
            elements = [self.encode(element, parents) for element in value]
            # Sets have no order, so give equal sets the same encoding.
            return _tag(type(value).__name__, sorted(elements, key=json.dumps))
        for plain_type, to_plain in _TO_PLAIN.items():
            if isinstance(value, plain_type):
                self.losses.append(
                    f"{_class_path(value)} saved as {plain_type.__name__}"
                )
                return self.encode(to_plain(value), parents)
        if ItemAdapter.is_item(value):
            return self._item(value, parents)
        return self._lost(f"not saved, because its type is {_class_path(value)}")

    def _dict(self, value: dict[Any, Any], parents: tuple[int, ...]) -> Any:
        pairs = [
            [self.encode(key, parents), self.encode_field(key, element, parents)]
            for key, element in value.items()
        ]
        has_plain_keys = all(type(key) is str for key in value) and TYPE not in value
        # Removing secrets can make two keys equal. Pairs keep them both.
        if has_plain_keys and len({key for key, _ in pairs}) == len(pairs):
            return dict(pairs)
        return _tag("dict", pairs)

    def _item(self, item: Any, parents: tuple[int, ...]) -> JsonObject:
        path = _class_path(item)
        if _find_item_class(path) is not type(item):
            self.losses.append(f"{path} saved as a dict, because replay cannot find it")
            return dict(self._item_fields(item, parents))
        encoded = _tag("item", dict(self._item_fields(item, parents)))
        return encoded | {"class": path}

    def _item_fields(
        self, item: Any, parents: tuple[int, ...]
    ) -> Iterable[tuple[str, Any]]:
        for name, value in ItemAdapter(item).items():
            yield name, self.encode_field(name, value, parents)

    def _lost(self, description: str) -> JsonObject:
        self.losses.append(description)
        return _tag("not saved", description)


def decode_fields(data: JsonObject) -> dict[str, Any]:
    return {name: decode(value) for name, value in data.items()}


def decode(data: Any) -> Any:
    """Rebuild an encoded value.

    Raises ``ValueError`` if a tag or an item class is not known.
    """
    if isinstance(data, list):
        return [decode(element) for element in data]
    if not isinstance(data, dict):
        return data
    if TYPE not in data:
        return decode_fields(data)
    tag, value = data[TYPE], data.get(VALUE)
    if tag == "item":
        return _build_item(str(data["class"]), decode_fields(data[VALUE]))
    if tag in _FROM_VALUE:
        return _FROM_VALUE[tag](value)
    raise ValueError(f"unknown type tag {tag!r}")


def is_empty(data: Any) -> bool:
    """Whether an encoded value is None, or empty text or container.

    Zero and False are real values.
    """
    if isinstance(data, dict) and data.get(TYPE) in _CAN_BE_EMPTY:
        return not data[VALUE]
    return data is None or data in ("", [], {})


_CAN_BE_EMPTY = ("bytes", "dict", "frozenset", "item", "set", "tuple")

_TO_TEXT: dict[type, Callable[[Any], Any]] = {
    date: date.isoformat,
    datetime: datetime.isoformat,
    time: time.isoformat,
    timedelta: lambda value: [value.days, value.seconds, value.microseconds],
    Decimal: str,
}

# Subclasses, such as enums of strings, are saved as the type they extend. The
# methods are called on the plain type, because a subclass can override them.
_TO_PLAIN: dict[type, Callable[[Any], Any]] = {
    str: str.__str__,
    int: int.__int__,
    float: float.__float__,
    dict: dict,
    list: list,
    tuple: tuple,
}

_FROM_VALUE: dict[str, Callable[[Any], Any]] = {
    "bytes": b64decode,
    "date": date.fromisoformat,
    "datetime": datetime.fromisoformat,
    "time": time.fromisoformat,
    "timedelta": lambda value: timedelta(*value),
    "Decimal": Decimal,
    "dict": lambda pairs: {decode(key): decode(value) for key, value in pairs},
    "tuple": lambda elements: tuple(map(decode, elements)),
    "set": lambda elements: set(map(decode, elements)),
    "frozenset": lambda elements: frozenset(map(decode, elements)),
    "not saved": NotSaved,
}


def _tag(name: str, value: Any) -> JsonObject:
    return {TYPE: name, VALUE: value}


def _cut(text: str) -> JsonObject:
    """Replace a value that is too large. The hash still shows if it changed."""
    digest = sha256(text.encode()).hexdigest()
    return _tag("not saved", f"too large ({len(text)} bytes, SHA-256 {digest})")


def _class_path(value: Any) -> str:
    return f"{type(value).__module__}:{type(value).__qualname__}"


def _find_item_class(path: str) -> type | None:
    """Find an item class among the modules that are already imported.

    Importing the module instead would let a recording choose which code runs.
    """
    module_name, _, qualified_name = path.partition(":")
    found: Any = sys.modules.get(module_name)
    for name in qualified_name.split("."):
        found = getattr(found, name, None)
    if isinstance(found, type) and ItemAdapter.is_item_class(found):
        return found
    return None


def _build_item(path: str, fields: dict[str, Any]) -> Any:
    item_class: Any = _find_item_class(path)
    if item_class is None:
        raise ValueError(f"the spider has no item class {path!r}")
    if issubclass(item_class, Item):
        return item_class(fields)
    if hasattr(item_class, "model_construct"):
        return item_class.model_construct(**fields)
    if not is_dataclass(item_class) and not hasattr(item_class, "__attrs_attrs__"):
        raise ValueError(f"{path!r} is not a supported item class")
    # The fields already went through the constructor when the item was made.
    # Doing that again could change them. This also works for frozen classes.
    item = object.__new__(item_class)
    for name, value in fields.items():
        object.__setattr__(item, name, value)
    return item
