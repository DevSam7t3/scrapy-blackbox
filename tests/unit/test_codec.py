from __future__ import annotations

import json
import math
import sys
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum, StrEnum
from functools import cached_property
from time import perf_counter
from typing import Any, Generic, TypeVar
from zoneinfo import ZoneInfo

import attrs
import pydantic
import pytest
import scrapy
from scrapy.http import Headers

from scrapy_blackbox.codec import (
    MAX_FIELD_SIZE,
    VALUE_COST,
    Encoder,
    NotSaved,
    decode,
    decode_fields,
    is_empty,
)
from scrapy_blackbox.redact import Redactor

T = TypeVar("T")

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


class PydanticItem(pydantic.BaseModel):
    name: str
    price: Decimal = Decimal(0)


class PrivatePydanticItem(pydantic.BaseModel):
    name: str
    _cache: str = pydantic.PrivateAttr("full")


class ItemWithConstructor(scrapy.Item):
    url = scrapy.Field()

    def __init__(self, url: str | None = None) -> None:
        super().__init__()
        self["url"] = url


@dataclass
class ItemWithSlug:
    title: str

    def __post_init__(self) -> None:
        self.slug = self.title.lower()


@dataclass
class LinkedItem:
    name: str
    related: list[LinkedItem] = field(default_factory=list)


@dataclass
class ItemWithCache:
    name: str

    @cached_property
    def upper(self) -> str:
        return self.name.upper()


@dataclass
class GenericItem(Generic[T]):
    value: T


class Hidden:
    __slots__ = ("__hidden",)

    def hide(self) -> None:
        self.__hidden = "state"


@dataclass
class SlotItem(Hidden):
    name: str

    def __post_init__(self) -> None:
        self.hide()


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
        PydanticItem(name="Relay", price=Decimal("9.50")),
        ItemWithConstructor("https://a.example/"),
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


class BrokenZone(tzinfo):
    def utcoffset(self, moment: datetime | None) -> timedelta:
        raise RuntimeError

    def dst(self, moment: datetime | None) -> None:
        return None

    def tzname(self, moment: datetime | None) -> None:
        return None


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
        ("ü" * (MAX_FIELD_SIZE + 1), "too large"),
        (b"a" * (MAX_FIELD_SIZE + 1), "too large"),
        (list(range(MAX_FIELD_SIZE)), "too large"),
        (["a" * 1000] * 300, "too large"),
        ([Decimal("1" * 100_000)] * 3, "too large"),
        (10**5000, "the number is too long"),
        (datetime(2026, 1, 1, tzinfo=BrokenZone()), "raised RuntimeError"),
    ],
    ids=[
        "unknown type",
        "deep",
        "recursive",
        "long text",
        "long bytes",
        "long list",
        "many texts",
        "long decimals",
        "long number",
        "failing type",
    ],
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
    assert encoded.losses == {"5": "the name was changed"}


def test_an_unsaved_value_becomes_a_placeholder() -> None:
    assert isinstance(restore(object()), NotSaved)


def test_a_text_of_the_largest_size_is_saved() -> None:
    text = "ü" * (MAX_FIELD_SIZE - VALUE_COST)

    assert restore(text) == text


def test_long_texts_that_differ_stay_different() -> None:
    first = encoder.fields({"field": "a" * (MAX_FIELD_SIZE + 1)}).data
    second = encoder.fields({"field": "b" * (MAX_FIELD_SIZE + 1)}).data

    assert first != second


def test_items_that_refer_to_each_other_do_not_take_forever() -> None:
    items = [LinkedItem(str(number)) for number in range(30)]
    for item in items:
        item.related = list(items)

    started_at = perf_counter()
    encoded = encoder.item(items[0])

    assert perf_counter() - started_at < 2
    assert encoded["related"]["$type"] == "not saved"


def test_attributes_that_are_not_fields_are_reported() -> None:
    items = {"slug": ItemWithSlug("Relay"), "private": PrivatePydanticItem(name="a")}

    losses = encoder.fields(items).losses

    assert set(losses) == {"slug", "private"}
    assert "attributes that are not fields" in losses["slug"]


def test_field_names_that_become_equal_are_both_saved() -> None:
    encoded = encoder.fields({1: "a", "1": "b", "/?token=x": 1, "/?token=y": 2})

    assert encoded.data == {
        "1": "a",
        "1 (another)": "b",
        "/?token=[redacted]": 1,
        "/?token=[redacted] (another)": 2,
    }


def test_equal_sets_have_the_same_encoding() -> None:
    # The two sets are iterated in a different order.
    first, second = {"a": {8, 0}}, {"a": {0, 8}}

    assert json.dumps(encoder.fields(first).data) == json.dumps(
        encoder.fields(second).data
    )


@pytest.mark.parametrize(
    "value",
    [
        {"headers": {"X-Api-Key": "s3cr3t", "X-Sid": "s3cr3t"}},
        {"headers": Headers({"Authorization": "s3cr3t", "X-Sid": "s3cr3t"})},
        {"headers": [("Authorization", "s3cr3t"), (b"set-cookie", b"s3cr3t")]},
        {b"token": "s3cr3t"},
        {"user[password]": "s3cr3t"},
        {"proxy": "u:s3cr3t@proxy.example:80"},
        {"proxies": {"http": b"//u:s3cr3t@proxy.example"}},
        {"http_proxy": "u:s3cr3t@proxy.example"},
        {"headers": [["Authorization", "s3cr3t"]]},
        ("token", "s3cr3t"),
        {"raw": b"/?token=s3cr3t"},
    ],
    ids=repr,
)
def test_no_form_of_a_secret_is_saved(value: Any) -> None:
    redactor = Redactor(headers=["X-Sid"])
    encoded = Encoder(redactor).fields({"field": value}, redactor.secret_keys())

    # Decode it, because base64 would hide a secret from a text search.
    assert "s3cr3t" not in repr(decode_fields(encoded.data))
    assert "s3cr3t" not in json.dumps(encoded.data)
    assert encoded.losses


@pytest.mark.parametrize(
    "value",
    [
        ["token", "ring"],
        {"token", "ring"},
        # Only the proxy itself is treated as an address with credentials.
        {"proxy": "a.example:80", "contact": "joe@a.example"},
    ],
    ids=repr,
)
def test_ordinary_values_are_not_mistaken_for_secrets(value: Any) -> None:
    encoded = encoder.fields({"field": value}, Redactor().secret_keys())

    assert decode_fields(encoded.data) == {"field": value}
    assert encoded.losses == {}


def test_a_long_text_can_be_decoded() -> None:
    assert isinstance(restore("a" * (MAX_FIELD_SIZE + 1)), NotSaved)


def test_pydantic_items_remember_which_fields_were_set() -> None:
    restored = restore(PydanticItem(name="Relay"))

    assert restored.model_dump(exclude_unset=True) == {"name": "Relay"}


def test_values_that_python_calculates_again_are_not_reported() -> None:
    item = ItemWithCache("Relay")
    assert item.upper == "RELAY"

    assert encoder.fields({"field": item}).losses == {}
    assert encoder.fields({"field": GenericItem[int](1)}).losses == {}


def test_a_private_slot_is_reported() -> None:
    assert "field" in encoder.fields({"field": SlotItem("Relay")}).losses


def test_a_field_name_that_cannot_be_read_does_not_lose_the_others() -> None:
    class BrokenName:
        def __str__(self) -> str:
            raise RuntimeError

    encoded = encoder.fields({BrokenName(): 1, "price": 2})

    assert encoded.data == {"unreadable name": 1, "price": 2}


@pytest.mark.parametrize("value", [None, "", b""])
def test_an_empty_secret_is_kept(value: Any) -> None:
    encoded = encoder.fields({"token": value}, Redactor().secret_keys())

    assert decode_fields(encoded.data) == {"token": value}
    assert encoded.losses == {}


def test_encoded_data_can_be_cleaned_again() -> None:
    data = encoder.fields({"a": ["/?sid=s3cr3t", 5, {"/?sid=s3cr3t": None}]}).data

    cleaned = Encoder(Redactor(params=["sid"])).clean(data)

    assert cleaned == {"a": ["/?sid=[redacted]", 5, {"/?sid=[redacted]": None}]}


def test_a_local_item_class_is_saved_as_a_dict() -> None:
    @dataclass
    class LocalItem:
        name: str

    assert restore(LocalItem("Relay")) == {"name": "Relay"}
    assert "replay cannot find it" in encoder.fields({"a": LocalItem("b")}).losses["a"]


def test_items_become_their_fields() -> None:
    assert encoder.item(DataclassItem("Relay")) == {"name": "Relay", "offers": []}
    assert encoder.item("not an item") == {
        "$type": "not saved",
        "value": "it is not an item, but builtins:str",
    }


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
        {"a": value, "token": "s3cr3t", "fine": 1}, Redactor().secret_keys(["session"])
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
        {"$type": "item", "class": "concurrent.futures:Future", "value": {}},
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
