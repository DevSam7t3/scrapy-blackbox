"""Gives similar failures one name, so that the report can show them together."""

from __future__ import annotations

import json
from enum import StrEnum

from scrapy_blackbox.explain import Answer, Result
from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.outcomes import ItemOutcome, State
from scrapy_blackbox.store.queries import Row


class Tone(StrEnum):
    """How a request is shown."""

    BAD = "bad"
    GOOD = "good"
    # Scrapy left it out on purpose, such as a duplicate.
    SKIPPED = "skipped"
    # It did not get to its end, for example because the crawl was stopped.
    OPEN = "open"


# The callback of requests that a callback awaited, or that Scrapy made for itself, such
# as robots.txt.
WITHOUT_CALLBACK = "NO_CALLBACK"


def tone_of(row: Row, *, is_continued: bool = False) -> Tone:
    """How a request went, by its saved columns and those of its page.

    The whole report uses this one answer, so that its numbers always agree.
    """
    if row["reasons_json"] is not None:
        if row["reasons_json"] != "[]":
            return Tone.BAD
        return Tone.GOOD if row["is_finished"] else Tone.OPEN
    match row["state"]:
        case State.DROPPED | State.OFFSITE | State.YIELDED:
            return Tone.SKIPPED
        case State.SCHEDULED | State.DOWNLOADING:
            return Tone.OPEN
        case State.FAILED if not is_continued:
            return Tone.BAD
        case _:
            return Tone.GOOD


def problem_title(result: Result) -> str:
    """A short name that does not contain anything of the single page."""
    request = result.request
    callback = callback_text(request["callback"])
    match result.answer:
        case Answer.MISSING_FIELD:
            return _missing_title(result)
        case Answer.CALLBACK_ERROR:
            stages = ("callback", "errback")
            types = [row["type"] for row in result.errors if row["stage"] in stages]
            return f"{types[0] if types else 'An error'} in {callback}"
        case Answer.MIDDLEWARE_ERROR:
            return "An error in a middleware"
        case Answer.STATUS_REJECTED:
            status = result.page["status"] if result.page else request["http_status"]
            return f"The server answered {status}"
        case Answer.DOWNLOAD_FAILED:
            return f"The download failed: {request['error_type']}"
        case Answer.NOTHING_YIELDED:
            return f"{callback} yielded nothing"
        case Answer.ITEM_LOST:
            return _lost_title(result)
        case _:
            return "Another problem"


def _missing_title(result: Result) -> str:
    names = sorted({n for row in result.items for n in json.loads(row["missing_json"])})
    shown = " and ".join(f'"{name}"' for name in names[:2])
    if len(names) > 2:
        shown = f'"{names[0]}" and {len(names) - 1} more fields'
    return f"{shown} {'is' if len(names) == 1 else 'are'} empty"


def _lost_title(result: Result) -> str:
    outcomes = {row["outcome"] for row in result.items}
    if ItemOutcome.ERROR in outcomes:
        reasons = [r["reason"] for r in result.items if r["outcome"] == "error"]
        kind = (reasons[0] or "").partition(":")[0]
        return f"A pipeline raised {kind or 'an error'}"
    if ItemOutcome.DROPPED in outcomes:
        return "A pipeline dropped items"
    return "A middleware removed items"
