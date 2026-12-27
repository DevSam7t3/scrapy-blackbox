"""Saved pages, as a replay needs them."""

from __future__ import annotations

from dataclasses import dataclass, field

from scrapy_blackbox.codec import JsonObject


@dataclass(frozen=True, slots=True)
class SavedResponse:
    """Everything that is needed to build a response again."""

    url: str
    status: int
    response_class: str
    # Header names with a list of values.
    headers: JsonObject
    encoding: str | None
    body: bytes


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
    error_type: str | None = None
    error_text: str | None = None
    problem: str | None = None

    def fits(self, fingerprint: str, method: str, url: str) -> bool:
        """Whether this is the answer to such a request, by its clean URL."""
        if self.fingerprint is not None:
            return self.fingerprint == fingerprint
        return (self.method, self.url) == (method, url)


@dataclass(frozen=True, slots=True)
class RecordedPage(SavedResponse):
    """A response, the callback that parsed it, and the items it yielded.

    ``cb_kwargs``, ``meta`` and ``items`` hold encoded values. See ``codec``.
    """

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
    method: str = "GET"
    # What its callback awaited, in the order of the requests.
    answers: list[InlineAnswer] = field(default_factory=list)
