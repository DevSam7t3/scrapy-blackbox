"""The options that settings, rules and metadata share, and how to check them."""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum
from typing import Any


class RecordLevel(StrEnum):
    """How much is saved about a request."""

    NONE = "none"
    FAILURES = "failures"
    EVENTS = "events"
    FULL = "full"


class BodyMode(StrEnum):
    """Which page bodies are kept."""

    NONE = "none"
    SMART = "smart"
    ALL = "all"


class ReportMode(StrEnum):
    """When a crawl ends with an HTML report."""

    OFF = "off"
    # Only if something went wrong.
    FAILURES = "failures"
    ALWAYS = "always"


def clean_names(value: Any) -> tuple[str, ...]:
    """Check a list of names, and remove the spaces around them.

    Raises ``TypeError`` or ``ValueError`` for anything else.
    """
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise TypeError
    names = tuple(name.strip() if isinstance(name, str) else "" for name in value)
    if not all(names):
        raise ValueError
    return names


def clean_names_to_hide(value: Any) -> tuple[str, ...]:
    """Also refuse a badly written list, such as the text "['token']".

    It would otherwise be taken for one odd name, and protect nothing.
    """
    names = clean_names(value)
    if any(set(name) & set("[]{}\"'") for name in names):
        raise ValueError("a list of names")
    return names


def _share(value: Any) -> float:
    if isinstance(value, bool) or not 0 <= value <= 1:
        raise ValueError
    return float(value)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError
    return value


def _boolean(value: Any) -> bool:
    if not isinstance(value, bool):
        raise TypeError
    return value


def _names_to_hide(value: Any) -> tuple[str, ...]:
    return clean_names_to_hide([value] if isinstance(value, str) else value)


# Each parser raises TypeError or ValueError if the value is not allowed.
Parsers = dict[Any, Callable[[Any], Any]]

RULE_OPTIONS: Parsers = {
    "record": RecordLevel,
    "body": BodyMode,
    "sample": _share,
    "tags": clean_names,
    "required": clean_names,
    "report": _boolean,
}

META_OPTIONS: Parsers = RULE_OPTIONS | {
    "key": _text,
    "note": _text,
    "redact": _names_to_hide,
    "inherit": _boolean,
}
