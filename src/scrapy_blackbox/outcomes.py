"""The words that a recording uses for what happened."""

from __future__ import annotations

from enum import StrEnum


class Kind(StrEnum):
    """Where a request came from."""

    START = "start"
    CALLBACK = "callback"
    RETRY = "retry"
    REDIRECT = "redirect"
    INLINE = "inline"
    OTHER = "other"


class State(StrEnum):
    """How far a request got."""

    YIELDED = "yielded"
    SCHEDULED = "scheduled"
    OFFSITE = "offsite"
    DROPPED = "dropped"
    DOWNLOADING = "downloading"
    DONE = "done"
    FAILED = "failed"


class Reason(StrEnum):
    """Why a page counts as a failure."""

    HTTP_ERROR = "http_error"
    CALLBACK_ERROR = "callback_error"
    # Another spider middleware raised an error.
    MIDDLEWARE_ERROR = "middleware_error"
    EMPTY_OUTPUT = "empty_output"
    MISSING_FIELD = "missing_field"
    # A field is empty that was filled in nearly all items of earlier runs.
    FIELD_DROP = "field_drop"
    ITEM_DROPPED = "item_dropped"
    ITEM_ERROR = "item_error"


class ItemOutcome(StrEnum):
    """What became of an item."""

    SCRAPED = "scraped"
    DROPPED = "dropped"
    ERROR = "error"
    # Another spider middleware removed or replaced it.
    FILTERED = "filtered"
    # The run ended first.
    UNFINISHED = "unfinished"


class BodyState(StrEnum):
    """Why a body is saved or missing."""

    SAVED = "saved"
    SAMPLED_OUT = "sampled_out"
    TOO_LARGE = "too_large"
    WRONG_TYPE = "wrong_type"
    BUFFER_FULL = "buffer_full"
    CAP_REACHED = "cap_reached"
    OFF = "off"
    # Its page is only in the export because it led to another one.
    NOT_EXPORTED = "not_exported"


# What to tell people about each state.
BODY_TEXTS = {
    BodyState.SAVED: "saved",
    BodyState.SAMPLED_OUT: "not saved, because the page was good. See BLACKBOX_SAMPLE",
    BodyState.TOO_LARGE: "not saved, because it is too large. See BLACKBOX_MAX_BODY_KB",
    BodyState.WRONG_TYPE: (
        "not saved, because of its type. See BLACKBOX_CONTENT_TYPES"
    ),
    BodyState.BUFFER_FULL: (
        "lost, because too many pages were waiting. See BLACKBOX_BUFFER_MB"
    ),
    BodyState.CAP_REACHED: (
        "not saved, because the recording is too large. See BLACKBOX_MAX_RUN_MB"
    ),
    BodyState.OFF: "not saved, because the settings or the request asked for that",
    BodyState.NOT_EXPORTED: "not in this export, and neither are its items",
}
