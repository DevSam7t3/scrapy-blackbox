"""Saved pages, as a replay needs them."""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field
from typing import NamedTuple

from scrapy_blackbox.codec import JsonObject


class FollowedRequest(NamedTuple):
    """A request that a callback yielded."""

    text: str
    # Tells apart requests that only differ in their body, if that is known.
    fingerprint: str | None = None


class RaisedError(NamedTuple):
    type: str
    text: str | None = None


@dataclass(frozen=True, slots=True)
class PackedBody:
    """A compressed body. All pages of a large recording do not fit in memory."""

    data: bytes

    def unpack(self) -> bytes:
        return zlib.decompress(self.data)


@dataclass(frozen=True, slots=True)
class SavedResponse:
    """Everything that is needed to build a response again."""

    url: str
    status: int
    response_class: str
    # Header names with a list of values.
    headers: JsonObject
    encoding: str | None
    body: bytes | PackedBody


@dataclass(frozen=True, slots=True)
class InlineAnswer:
    """What a callback got when it awaited a request.

    It has a response, or the error that the callback got instead, or the problem
    why the recording knows neither.
    """

    method: str
    url: str
    # Missing in recordings that were made by 0.1.0a2 or earlier.
    fingerprint: str | None
    response: SavedResponse | None = None
    # What retries, redirects and the download added to the meta of the request.
    meta: JsonObject = field(default_factory=dict)
    # The URL of the last request, if there was a redirect.
    final_url: str | None = None
    error_type: str | None = None
    error_text: str | None = None
    problem: str | None = None


@dataclass(frozen=True, slots=True)
class RecordedPage(SavedResponse):
    """A response, the callback that parsed it, and the items it yielded.

    ``cb_kwargs``, ``meta`` and ``items`` hold encoded values. See ``codec``.
    """

    callback: str
    cb_kwargs: JsonObject
    meta: JsonObject
    items: list[JsonObject]
    # The error that the callback raised, if it did.
    error: RaisedError | None = None
    # Why the page cannot be replayed at all, if that is so.
    replay_problem: str | None = None
    # What a replay cannot restore exactly, and why. Never holds the values.
    losses: list[str] = field(default_factory=list)
    # The names of the classes of the items.
    item_classes: list[str] = field(default_factory=list)
    # It can differ from the URL of the response, for example by a #fragment.
    request_url: str | None = None
    method: str = "GET"
    priority: int = 0
    # What its callback awaited, in the order of the requests.
    answers: list[InlineAnswer] = field(default_factory=list)
    request_id: str | None = None
    # The function that parsed the page, as the recording shows it.
    shown_callback: str = ""
    # Why the page counts as a failure.
    reasons: list[str] = field(default_factory=list)
    # How many requests the callback yielded, if that is known.
    n_requests: int | None = None
    # The requests themselves, if the recording has all of them.
    requests: list[FollowedRequest] | None = None
    # Fields that an item of a class should have had, but did not.
    missing_fields: dict[str, list[str]] = field(default_factory=dict)


def followed_request(
    method: str, url: str, callback: str, fingerprint: str | None
) -> FollowedRequest:
    """Without a body the text says everything, so a fingerprint is not needed."""
    has_body = method not in ("GET", "HEAD")
    text = f"{method} {url} for {callback}"
    return FollowedRequest(text, fingerprint if has_body else "no body")
