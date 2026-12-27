"""A saved page, as a replay needs it."""

from __future__ import annotations

from dataclasses import dataclass, field

from scrapy_blackbox.codec import JsonObject


@dataclass(frozen=True, slots=True)
class RecordedPage:
    """A response, the callback that parsed it, and the items it yielded.

    ``cb_kwargs``, ``meta`` and ``items`` hold encoded values. See ``codec``.
    """

    url: str
    status: int
    response_class: str
    # Header names with a list of values.
    headers: JsonObject
    encoding: str | None
    body: bytes
    callback: str
    cb_kwargs: JsonObject
    meta: JsonObject
    items: list[JsonObject]
    # The type of the error that the callback raised, if it did.
    error_type: str | None = None
    # Why the page cannot be replayed at all, if that is so.
    replay_problem: str | None = None
    # What a replay cannot restore exactly, and why. Never holds the values.
    losses: list[str] = field(default_factory=list)
