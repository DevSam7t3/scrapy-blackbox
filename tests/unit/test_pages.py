from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import pytest
import scrapy

from scrapy_blackbox.pages import arguments_to_json, item_to_json


@dataclass
class DataclassItem:
    name: str


class Color(StrEnum):
    RED = "red"


class ScrapyItem(scrapy.Item):
    name = scrapy.Field()


@pytest.mark.parametrize(
    "item", [{"name": "Relay"}, DataclassItem("Relay"), ScrapyItem(name="Relay")]
)
def test_every_item_type_becomes_plain_data(item: Any) -> None:
    assert item_to_json(item) == {"name": "Relay"}


@pytest.mark.parametrize(
    "value",
    [(1, 2), {1: "a"}, [{"deep": (1,)}], defaultdict(int), Color.RED, object(), b"a"],
)
def test_arguments_that_json_would_change_are_refused(value: Any) -> None:
    with pytest.raises(TypeError):
        arguments_to_json({"value": value})


def test_arguments_are_copied() -> None:
    arguments = {"tags": ["a"]}
    copy = arguments_to_json(arguments)
    arguments["tags"].append("b")

    assert copy == {"tags": ["a"]}
