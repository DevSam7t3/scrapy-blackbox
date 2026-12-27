"""What is saved about one page."""

from __future__ import annotations

from dataclasses import dataclass

from scrapy_blackbox.codec import JsonObject


@dataclass(frozen=True, slots=True)
class RecordedPage:
    """A response, the callback that parsed it, and the items it yielded.

    ``cb_kwargs``, ``meta`` and ``items`` hold encoded values. See ``codec``.
    """

    url: str
    status: int
    response_class: str
    content_type: str
    encoding: str | None
    body: bytes
    callback: str
    cb_kwargs: JsonObject
    meta: JsonObject
    items: list[JsonObject]
    # What a replay cannot restore exactly, and why. Never holds the values.
    losses: list[str]
