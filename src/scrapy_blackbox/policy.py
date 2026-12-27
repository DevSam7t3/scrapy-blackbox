"""Decides what to save about each request."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from typing import Any

from scrapy_blackbox.config import (
    BodyMode,
    Config,
    RecordLevel,
    clean_names,
    clean_names_to_hide,
)
from scrapy_blackbox.outcomes import BodyState

logger = logging.getLogger(__name__)

META_KEY = "blackbox"
ANY_CLASS = "*"


@dataclass(frozen=True, slots=True)
class Decision:
    """The options that apply to one request."""

    record: RecordLevel
    body: BodyMode
    sample: float
    key: str | None = None
    tags: tuple[str, ...] = ()
    note: str | None = None
    # Replaces BLACKBOX_REQUIRED_FIELDS for this request, unless it is None.
    required: tuple[str, ...] | None = None
    # More meta and cb_kwargs keys to hide. This can only add to the defaults.
    redact: tuple[str, ...] = ()


class Policy:
    """Combines the settings with ``request.meta["blackbox"]``.

    Metadata wins over settings, one option at a time. It cannot change the
    safety limits: redaction, body size and content types.
    """

    def __init__(self, config: Config) -> None:
        self._config = config
        self._defaults = Decision(config.record, config.body, config.sample)
        self._has_warned = False
        self._has_warned_about_redact = False

    def decide(self, meta_value: Any = None) -> Decision:
        """The decision for a request, given its ``blackbox`` meta value."""
        if meta_value is None:
            return self._defaults
        if meta_value is True:
            return replace(self._defaults, record=RecordLevel.FULL, body=BodyMode.ALL)
        if meta_value is False:
            return replace(self._defaults, record=RecordLevel.NONE)
        if isinstance(meta_value, str):
            meta_value = {"record": meta_value}
        if not isinstance(meta_value, dict):
            self._warn(f"{meta_value!r} is not True, False, a level or a dict")
            return self._defaults
        return replace(self._defaults, **self._read_options(meta_value))

    def required_fields(self, decision: Decision, item_class: str) -> frozenset[str]:
        """The fields that must not be empty in an item of this class."""
        if decision.required is not None:
            return frozenset(decision.required)
        required = self._config.required_fields
        return frozenset(required.get(item_class, ()) + required.get(ANY_CLASS, ()))

    def body_problem(
        self, content_type: str, size: int, is_text: bool
    ) -> BodyState | None:
        """Why a body may never be saved, whatever the metadata asks for."""
        if size > self._config.max_body_kb * 1024:
            return BodyState.TOO_LARGE
        mime_type = content_type.partition(";")[0].strip().lower()
        if not mime_type:
            return None if is_text else BodyState.WRONG_TYPE
        allowed = self._config.content_types
        if any(fnmatchcase(mime_type, pattern.lower()) for pattern in allowed):
            return None
        return BodyState.WRONG_TYPE

    def _read_options(self, options: dict[Any, Any]) -> dict[str, Any]:
        """Keep the valid options, and warn about the others."""
        valid: dict[str, Any] = {}
        for name, value in options.items():
            if name not in _OPTION_PARSERS:
                self._warn(f"unknown option {name!r}")
                continue
            try:
                valid[name] = _OPTION_PARSERS[name](value)
            except (TypeError, ValueError):
                self._warn(f"{value!r} is not allowed for {name!r}")
                if name == "redact":
                    return self._refuse()
        return valid

    def _refuse(self) -> dict[str, Any]:
        """Save nothing, because it is not known what must be hidden."""
        if not self._has_warned_about_redact:
            self._has_warned_about_redact = True
            logger.error(
                'Requests with a "redact" value that is not a list of names are not '
                "recorded, because they could hold a secret."
            )
        return {"record": RecordLevel.NONE}

    def _warn(self, problem: str) -> None:
        # Once per crawl, because the same mistake is often in every request.
        if not self._has_warned:
            self._has_warned = True
            logger.warning(
                'Ignored a value in meta["%s"]: %s. Similar problems in this crawl '
                "are not logged.",
                META_KEY,
                problem,
            )


def _share(value: Any) -> float:
    if isinstance(value, bool) or not 0 <= value <= 1:
        raise ValueError
    return float(value)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError
    return value


def _names_to_hide(value: Any) -> tuple[str, ...]:
    return clean_names_to_hide([value] if isinstance(value, str) else value)


_OPTION_PARSERS: dict[Any, Callable[[Any], Any]] = {
    "record": RecordLevel,
    "body": BodyMode,
    "sample": _share,
    "key": _text,
    "tags": clean_names,
    "note": _text,
    "required": clean_names,
    "redact": _names_to_hide,
}
