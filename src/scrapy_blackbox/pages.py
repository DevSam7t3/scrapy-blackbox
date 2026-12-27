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
    # Names of the meta keys that the spider set. Their values are not saved.
    unsaved_meta: list[str]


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

    Raises ``TypeError`` or ``ValueError`` if JSON would change a value.
    """
    data: JsonObject = json.loads(json.dumps(dict(arguments)))
    if data != arguments:
        raise ValueError("JSON would change a value, such as a tuple or integer key")
    return data
