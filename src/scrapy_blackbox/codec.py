"""Turns Python values into JSON data and back, without pickle.

JSON has no dates, tuples and so on. Those become an object with a type tag,
such as ``{"$type": "date", "value": "2026-12-27"}``. Decoding a value never
imports a module and never calls the constructor of an item class.
"""

from __future__ import annotations

import json
import re
import sys
from base64 import b64decode, b64encode
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, is_dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import cached_property
from hashlib import sha256
from typing import Any

from itemadapter import ItemAdapter
from scrapy.item import Item

from scrapy_blackbox.redact import REDACTED, Redactor, is_secret_name

JsonObject = dict[str, Any]

TYPE = "$type"
VALUE = "value"
NOT_SAVED = "not saved"

MAX_DEPTH = 20

# The most characters or bytes in one field. Every value inside it also costs a
# little, so that a field with many small values is limited too.
MAX_FIELD_SIZE = 256 * 1024
VALUE_COST = 8

# Python refuses to write longer integers as text.
MAX_INTEGER_BITS = 10_000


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
        """Encode each field. ``secret_keys`` come from ``Redactor.secret_keys``."""
        data: JsonObject = {}
        losses: dict[str, str] = {}
        for original_name, value in fields.items():
            encoding = _Encoding(self._redactor, secret_keys)
            encoded = encoding.encode_whole_field(original_name, value)
            name = encoding.name_text(original_name)
            if name != original_name:
                encoding.losses.append("the name was changed")
            while name in data:
                name += " (another)"
            data[name] = encoded
            if encoding.losses:
                losses[name] = encoding.main_loss()
        return EncodedFields(data, losses)

    def item(self, item: Any) -> JsonObject:
        """Encode the fields of an item of any supported type."""
        if not ItemAdapter.is_item(item):
            return _tag(NOT_SAVED, f"it is not an item, but {_class_path(type(item))}")
        return self.fields(ItemAdapter(item)).data

    def clean(self, data: Any) -> Any:
        """Remove secrets from data that is already encoded.

        The recording can be older than a change to the redaction settings.
        """
        if isinstance(data, str):
            return self._redactor.text(data)
        if isinstance(data, list):
            return [self.clean(element) for element in data]
        if isinstance(data, dict):
            return {self.clean(key): self.clean(value) for key, value in data.items()}
        return data


class _FieldTooLargeError(Exception):
    pass


class _Encoding:
    """The encoding of one field, with a note of everything that was lost."""

    def __init__(self, redactor: Redactor, secret_keys: frozenset[str]) -> None:
        self._redactor = redactor
        self._secret_keys = secret_keys
        self._size_left = MAX_FIELD_SIZE
        self._is_in_proxy = False
        self.losses: list[str] = []

    def name_text(self, name: Any) -> str:
        try:
            return self._redactor.text(str(name))
        except Exception:
            return "unreadable name"

    def main_loss(self) -> str:
        """The first value that was not saved, or else the first loss."""
        not_saved = (loss for loss in self.losses if loss.startswith(NOT_SAVED))
        return next(not_saved, self.losses[0])

    def encode_whole_field(self, name: Any, value: Any) -> Any:
        """Encode a field, and mark it if that fails. Never raises an error."""
        try:
            return self._named_value(name, value, ())
        except _FieldTooLargeError:
            return self._lost("too large")
        except Exception as error:
            # The value has an unusual type whose own code failed.
            return self._lost(f"reading it raised {type(error).__name__}")

    def _named_value(self, name: Any, value: Any, parents: tuple[int, ...]) -> Any:
        if is_secret_name(name, self._secret_keys):
            return self._secret(value)
        was_in_proxy = self._is_in_proxy
        # Such as "proxy", "http_proxy" or "proxies".
        is_proxy = type(name) is str and re.search("prox(y|ies)", name, re.I)
        self._is_in_proxy = was_in_proxy or bool(is_proxy)
        encoded = self._encode(value, parents)
        self._is_in_proxy = was_in_proxy
        return encoded

    def _secret(self, value: Any) -> Any:
        if value is None or (type(value) in (str, bytes) and not value):
            # Nothing to hide, and the callback may check for it.
            return self._encode(value, ())
        self.losses.append("redacted")
        return REDACTED

    def _encode(self, value: Any, parents: tuple[int, ...]) -> Any:
        """Encode a value. ``parents`` are the ids of the containers around it."""
        self._spend(VALUE_COST)
        value_type = type(value)
        if value is None or value_type in (bool, float):
            return value
        if value_type is int:
            is_short = value.bit_length() <= MAX_INTEGER_BITS
            return value if is_short else self._lost("the number is too long")
        if value_type is str:
            return self._text(value)
        if value_type is bytes:
            return self._bytes(value)
        if value_type in _TO_TEXT:
            return self._simple(value)
        if id(value) in parents:
            return self._lost("it contains itself")
        if len(parents) >= MAX_DEPTH:
            return self._lost("it is nested too deeply")
        return self._container(value, (*parents, id(value)))

    def _spend(self, size: int) -> None:
        self._size_left -= size
        if self._size_left < 0:
            raise _FieldTooLargeError

    def _text(self, text: str) -> Any:
        if len(text) > MAX_FIELD_SIZE:
            return self._hash("text", text.encode("utf-8", "surrogatepass"))
        self._spend(len(text))
        return self._redact(text)

    def _bytes(self, value: bytes) -> JsonObject:
        if len(value) > MAX_FIELD_SIZE:
            return self._hash("bytes", value)
        self._spend(len(value))
        cleaned = self._redact(value.decode("latin-1")).encode("latin-1")
        return _tag("bytes", b64encode(cleaned).decode("ascii"))

    def _redact(self, text: str) -> str:
        redact = self._redactor.proxy if self._is_in_proxy else self._redactor.text
        cleaned = redact(text)
        if cleaned != text:
            self.losses.append("redacted")
        return cleaned

    def _hash(self, kind: str, content: bytes) -> JsonObject:
        """Describe a long text. The hash still shows whether it changed."""
        self.losses.append(f"{NOT_SAVED}: too large")
        digest = sha256(content).hexdigest()
        return _tag("hash", f"{len(content)} bytes of {kind}, SHA-256 {digest}")

    def _simple(self, value: Any) -> JsonObject:
        zone = getattr(value, "tzinfo", None)
        if zone is not None and type(zone) is not timezone:
            self.losses.append("time zone saved as an offset")
        content = _TO_TEXT[type(value)](value)
        self._spend(len(content))
        return _tag(type(value).__name__, content)

    def _container(self, value: Any, parents: tuple[int, ...]) -> Any:
        if type(value) is dict:
            return self._dict(value, parents)
        if type(value) is list:
            return self._elements(value, parents)
        if type(value) is tuple:
            return _tag("tuple", self._pair_or_elements(value, parents))
        if type(value) in (set, frozenset):
            # Sets have no order, so give equal sets the same encoding.
            elements = sorted(self._elements(value, parents), key=json.dumps)
            return _tag(type(value).__name__, elements)
        for plain_type, to_plain in _TO_PLAIN.items():
            if issubclass(type(value), plain_type):
                self.losses.append(
                    f"{_class_path(type(value))} saved as {plain_type.__name__}"
                )
                return self._encode(to_plain(value), parents)
        if ItemAdapter.is_item(value):
            return self._item(value, parents)
        return self._lost(f"its type is {_class_path(type(value))}")

    def _elements(self, values: Iterable[Any], parents: tuple[int, ...]) -> list[Any]:
        return [
            self._pair_or_elements(element, (*parents, id(element)))
            if type(element) is list
            and len(element) == 2
            and is_secret_name(element[0], self._secret_keys)
            else self._encode(element, parents)
            for element in values
        ]

    def _pair_or_elements(
        self, values: list[Any] | tuple[Any, ...], parents: tuple[int, ...]
    ) -> list[Any]:
        """Encode a sequence that can be a header or parameter: (name, value).

        A list counts as a pair only inside another sequence, because a list of
        two ordinary words is common.
        """
        if len(values) == 2 and is_secret_name(values[0], self._secret_keys):
            return [self._encode(values[0], parents), self._secret(values[1])]
        return self._elements(values, parents)

    def _dict(self, value: dict[Any, Any], parents: tuple[int, ...]) -> Any:
        pairs = [
            [self._encode(key, parents), self._named_value(key, element, parents)]
            for key, element in value.items()
        ]
        has_plain_keys = TYPE not in value and all(type(key) is str for key, _ in pairs)
        has_plain_keys = has_plain_keys and all(type(key) is str for key in value)
        # Removing secrets can make two keys equal. Pairs keep them both.
        if has_plain_keys and len({key for key, _ in pairs}) == len(pairs):
            return dict(pairs)
        return _tag("dict", pairs)

    def _item(self, item: Any, parents: tuple[int, ...]) -> JsonObject:
        fields = {
            name: self._named_value(name, value, parents)
            for name, value in ItemAdapter(item).items()
        }
        path = _class_path(type(item))
        if _find_item_class(path) is not type(item):
            self.losses.append(f"{path} saved as a dict, because replay cannot find it")
            return fields
        if _has_other_state(item, fields.keys()):
            self.losses.append(f"{path} has attributes that are not fields")
        encoded = _tag("item", fields) | {"class": path}
        if "__pydantic_fields__" in type(item).__dict__:
            encoded["set"] = sorted(item.__pydantic_fields_set__)
        return encoded

    def _lost(self, reason: str) -> JsonObject:
        self.losses.append(f"{NOT_SAVED}: {reason}")
        return _tag(NOT_SAVED, reason)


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
        return _build_item(
            str(data["class"]), decode_fields(data[VALUE]), data.get("set", ())
        )
    if tag in _FROM_VALUE:
        return _FROM_VALUE[tag](value)
    raise ValueError(f"unknown type tag {tag!r}")


def is_empty(data: Any) -> bool:
    """Whether an encoded value is None, or empty text or container.

    Zero and False are real values.
    """
    if isinstance(data, dict) and data.get(TYPE) in _CAN_BE_EMPTY:
        return not data.get(VALUE)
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
# methods of the plain type are used, because a subclass can override them.
_TO_PLAIN: dict[type, Callable[[Any], Any]] = {
    str: str.__str__,
    int: int.__int__,
    float: float.__float__,
    dict: lambda value: dict(dict.items(value)),
    list: lambda value: list(list.__iter__(value)),
    tuple: lambda value: tuple(tuple.__iter__(value)),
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
    "hash": NotSaved,
    NOT_SAVED: NotSaved,
}


def _tag(name: str, value: Any) -> JsonObject:
    return {TYPE: name, VALUE: value}


def has_unsaved_value(text: str) -> bool:
    """Whether encoded data, as JSON text, has a value that was not saved.

    Quotes inside a string are escaped, so a string cannot look like a tag.
    """
    return json.dumps({TYPE: NOT_SAVED})[1:-1] in text


def _class_path(item_class: type) -> str:
    return f"{item_class.__module__}:{item_class.__qualname__}"


def _find_item_class(path: str) -> Any:
    """Find an item class that ``_build_item`` supports, or return None.

    Only modules that are already imported are searched. Importing one instead
    would let a recording choose which code runs, and so would ``getattr``,
    because a module can define what it does.
    """
    module_name, _, qualified_name = path.partition(":")
    found: Any = sys.modules.get(module_name)
    for name in qualified_name.split("."):
        found = getattr(found, "__dict__", {}).get(name)
    is_supported = isinstance(found, type) and (
        issubclass(found, Item)
        or is_dataclass(found)
        or "__attrs_attrs__" in found.__dict__
        or "__pydantic_fields__" in found.__dict__
    )
    return found if is_supported else None


def _has_other_state(item: Any, field_names: Iterable[str]) -> bool:
    """Whether an item has attributes that its fields do not include."""
    names = set(getattr(item, "__dict__", {}))
    for ancestor in type(item).__mro__:
        slots = ancestor.__dict__.get("__slots__", ())
        for slot in (slots,) if isinstance(slots, str) else slots:
            is_private = slot.startswith("__") and not slot.endswith("__")
            prefix = f"_{ancestor.__name__.lstrip('_')}" if is_private else ""
            if hasattr(item, prefix + slot):
                names.add(prefix + slot)
        # Python calculates these again when they are needed.
        names -= {
            name
            for name, attribute in ancestor.__dict__.items()
            if isinstance(attribute, cached_property)
        }
    # pydantic keeps private attributes and extra fields here, if there are any.
    names -= {
        name
        for name in ("__pydantic_extra__", "__pydantic_private__")
        if not getattr(item, name, None)
    }
    return bool(names - set(field_names) - _BOOKKEEPING_ATTRIBUTES)


# Attributes that Python and the item libraries manage by themselves.
_BOOKKEEPING_ATTRIBUTES = frozenset(
    {
        "__dict__",
        "__orig_class__",
        "__pydantic_fields_set__",
        "__weakref__",
        "_attrs_cached_hash",
        "_values",
    }
)


def _build_item(
    path: str, fields: dict[str, Any], names_set: Iterable[str] = ()
) -> Any:
    """Build an item without calling its constructor.

    The values already went through the constructor when the spider made the
    item. A second time could change them, or have side effects.
    """
    item_class = _find_item_class(path)
    if item_class is None:
        raise ValueError(f"the spider has no item class {path!r}")
    item = item_class.__new__(item_class)
    if issubclass(item_class, Item):
        Item.__init__(item)
        for name, value in fields.items():
            Item.__setitem__(item, name, value)
        return item
    if "__pydantic_fields__" in item_class.__dict__:
        object.__setattr__(item, "__pydantic_fields_set__", set(names_set))
        object.__setattr__(item, "__pydantic_extra__", None)
        object.__setattr__(item, "__pydantic_private__", None)
    for name, value in fields.items():
        object.__setattr__(item, name, value)
    return item
