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
    content_type: str
    encoding: str | None
    body: bytes
    callback: str
    cb_kwargs: JsonObject
    items: list[JsonObject]


def item_to_json(item: Any) -> JsonObject:
    """Convert any supported item type to JSON data.

    Raises ``TypeError`` or ``ValueError`` if JSON cannot hold a value.
    """
    return to_json(ItemAdapter(item).asdict())


def to_json(data: Mapping[str, Any]) -> JsonObject:
    """Copy the data, keeping only what JSON can represent.

    Recorded and replayed values both pass through here, so a tuple that JSON
    turns into a list is not reported as a difference.
    """
    copy: JsonObject = json.loads(json.dumps(dict(data)))
    return copy
