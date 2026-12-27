from __future__ import annotations

import json
import math
import sys
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum, StrEnum
from typing import Any
from zoneinfo import ZoneInfo

import attrs
import pytest
import scrapy

from scrapy_blackbox.codec import (
    MAX_FIELD_BYTES,
    Encoder,
    NotSaved,
    decode,
    decode_fields,
    is_empty,
)
from scrapy_blackbox.redact import Redactor

encoder = Encoder(Redactor())


class ScrapyItem(scrapy.Item):
    name = scrapy.Field()
    offers = scrapy.Field()


@dataclass
class DataclassItem:
    name: str
    offers: list[Any] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class FrozenItem:
    name: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", self.name + "!")


@attrs.define
class AttrsItem:
    name: str
    _private: int = 0


class Color(StrEnum):
    RED = "red"


class MixedEnum(str, Enum):  # noqa: UP042
    RED = "red"


def restore(value: Any) -> Any:
    """Encode a value, write it as JSON text, and read it back."""
    data = json.loads(json.dumps(encoder.fields({"field": value}).data))
    return decode_fields(data)["field"]


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        0,
        10**40,
        1.5,
        math.inf,
        "ü\ud800",
        b"\x00\xff",
        date(2026, 12, 27),
        datetime(2026, 12, 27, 9, 15, 1, 5),
        datetime(2026, 12, 27, tzinfo=UTC),
        datetime(2026, 12, 27, tzinfo=timezone(timedelta(hours=5, minutes=30))),
        time(9, 15),
        timedelta(days=-1, microseconds=1),
        Decimal("9.50"),
        [1, [2]],
        (1, ("a",)),
        {1, 2},
        frozenset({"a"}),
        {"a": {"b": ()}},
        {1: "a", (1, 2): "b", None: "c"},
        {"$type": "date", "value": "not a tag"},
        ScrapyItem(name="Relay", offers=[ScrapyItem(name="inner")]),
        DataclassItem("Relay", [DataclassItem("inner"), Decimal(1)]),
        AttrsItem("Relay", 5),
        # Its constructor changes the name, so it must not run again.
        FrozenItem("Relay"),
    ],
    ids=repr,
)
def test_a_supported_value_survives_a_round_trip(value: Any) -> None:
    restored = restore(value)

    assert restored == value
    assert type(restored) is type(value)
    assert encoder.fields({"field": value}).losses == {}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Color.RED, "red"),
        (MixedEnum.RED, "red"),
        (OrderedDict(a=1), {"a": 1}),
        (
            datetime(2026, 7, 1, tzinfo=ZoneInfo("Europe/Berlin")),
            datetime(2026, 7, 1, tzinfo=timezone(timedelta(hours=2))),
        ),
    ],
    ids=repr,
)
def test_a_value_that_is_simplified_is_reported(value: Any, expected: Any) -> None:
    restored = restore(value)

    assert restored == expected
    assert type(restored) is type(expected)
    assert "field" in encoder.fields({"field": value}).losses


def recursive_list() -> list[Any]:
    value: list[Any] = []
    value.append(value)
    return value


def deep_list(depth: int) -> list[Any]:
    value: list[Any] = []
    for _ in range(depth - 1):
        value = [value]
    return value


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (object(), "its type is builtins:object"),
        (deep_list(21), "nested too deeply"),
        (recursive_list(), "contains itself"),
        ("a" * MAX_FIELD_BYTES, "too large"),
        (list(range(MAX_FIELD_BYTES)), "too large"),
    ],
    ids=["unknown type", "deep", "recursive", "long text", "long list"],
)
def test_a_value_that_cannot_be_saved_is_marked(value: Any, reason: str) -> None:
    encoded = encoder.fields({"field": value, "other": 1})

    assert reason in encoded.losses["field"]
    assert len(json.dumps(encoded.data)) < 2000
    assert encoded.data["other"] == 1


def test_the_deepest_allowed_value_is_saved() -> None:
    assert restore(deep_list(20)) == deep_list(20)


def test_keys_that_become_equal_are_both_saved() -> None:
    value = {"/?token=a": 1, "/?token=b": 2}

    encoded = encoder.fields({"field": value})

    assert [element for _, element in encoded.data["field"]["value"]] == [1, 2]


def test_a_field_name_that_is_not_text_is_reported() -> None:
    encoded = encoder.fields({5: "a"})

    assert encoded.data == {"5": "a"}
    assert encoded.losses == {"5": "name saved as text"}


def test_an_unsaved_value_becomes_a_placeholder() -> None:
    assert isinstance(restore(object()), NotSaved)


def test_large_values_that_differ_stay_different() -> None:
    first = encoder.fields({"field": "a" * MAX_FIELD_BYTES}).data
    second = encoder.fields({"field": "b" * MAX_FIELD_BYTES}).data

    assert first != second


def test_a_local_item_class_is_saved_as_a_dict() -> None:
    @dataclass
    class LocalItem:
        name: str

    assert restore(LocalItem("Relay")) == {"name": "Relay"}
    assert "replay cannot find it" in encoder.fields({"a": LocalItem("b")}).losses["a"]


def test_items_become_their_fields() -> None:
    assert encoder.item(DataclassItem("Relay")) == {"name": "Relay", "offers": []}
    with pytest.raises(TypeError):
        encoder.item("not an item")


def test_secrets_are_removed_at_every_depth() -> None:
    value = {
        "TOKEN": "s3cr3t",
        "note": "https://a.example/?token=s3cr3t",
        "raw": b"https://user:s3cr3t@a.example/",
        "history": ("/?password=s3cr3t", {5: {"Session": "s3cr3t"}}),
        "/?token=s3cr3t": {"/?token=s3cr3t"},
        "item": DataclassItem("https://a.example/?key=s3cr3t"),
    }

    encoded = encoder.fields(
        {"a": value, "token": "s3cr3t", "fine": 1}, Redactor().meta_keys(["session"])
    )

    assert "s3cr3t" not in json.dumps(encoded.data)
    assert "s3cr3t" not in repr(decode_fields(encoded.data))
    assert encoded.losses == {"a": "redacted", "token": "redacted"}


@pytest.mark.parametrize(
    "data",
    [
        {"$type": "pickle", "value": ""},
        {"$type": "item", "class": "os:system", "value": {}},
        {"$type": "item", "class": "antigravity:Item", "value": {}},
        {"$type": "item", "class": "builtins:dict", "value": {}},
        {"$type": "date", "value": "soon"},
    ],
)
def test_a_crafted_value_is_refused(data: Any) -> None:
    with pytest.raises(ValueError, match=r".+"):
        decode(data)
    assert "antigravity" not in sys.modules


@pytest.mark.parametrize(
    "value", [None, "", [], {}, (), set(), frozenset(), b"", ScrapyItem()], ids=repr
)
def test_empty_values(value: Any) -> None:
    assert is_empty(encoder.fields({"field": value}).data["field"])


@pytest.mark.parametrize(
    "value", [0, 0.0, False, " ", [None], (None,), Decimal(0), timedelta(0)], ids=repr
)
def test_values_that_are_not_empty(value: Any) -> None:
    assert not is_empty(encoder.fields({"field": value}).data["field"])
