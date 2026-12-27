"""What is saved about one page, and how it is turned into plain data."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from itemadapter import ItemAdapter

JsonObject = dict[str, Any]


@dataclass(frozen=True, slots=True)
class RecordedPage:
    """A response, the callback that parsed it, and the items it yielded."""

    url: str
    status: int
    response_class: str
    content_type: str
    encoding: str | None
    body: bytes
    callback: str
    cb_kwargs: JsonObject
    items: list[JsonObject]
    # What the callback could read but the recording does not hold. Names only.
    unsaved_inputs: list[str]


def item_to_json(item: Any) -> JsonObject:
    """Convert any supported item type to JSON data.

    Tuples become lists and keys become strings. Recorded and replayed items
    both pass through here, so that is not reported as a difference.

    Raises ``TypeError`` or ``ValueError`` if JSON cannot hold a value.
    """
    data: JsonObject = json.loads(json.dumps(ItemAdapter(item).asdict()))
    return data


def arguments_to_json(arguments: Mapping[str, Any]) -> JsonObject:
    """Copy callback arguments, which replay must be able to restore exactly.

    Raises ``TypeError`` if JSON would change or refuse a value.
    """
    for name, value in arguments.items():
        if not _survives_json(value):
            raise TypeError(f"JSON cannot restore the argument {name!r} exactly")
    data: JsonObject = json.loads(json.dumps(dict(arguments)))
    return data


def _survives_json(value: Any) -> bool:
    """Whether a value has the same type after a JSON round trip.

    Types are compared exactly, because JSON would turn a subclass such as
    ``defaultdict`` or ``StrEnum`` into its plain parent.
    """
    if type(value) is list:
        return all(_survives_json(element) for element in value)
    if type(value) is dict:
        return all(
            type(key) is str and _survives_json(element)
            for key, element in value.items()
        )
    return value is None or type(value) in (str, int, float, bool)
