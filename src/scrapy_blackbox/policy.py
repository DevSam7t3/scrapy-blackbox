"""Decides what to save about each request."""

from __future__ import annotations

import logging
from copy import deepcopy
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from typing import Any

from scrapy_blackbox.config import Config
from scrapy_blackbox.options import META_OPTIONS, BodyMode, RecordLevel
from scrapy_blackbox.outcomes import BodyState
from scrapy_blackbox.rules import Rule, host_of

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
    # Whether an HTML report must have or must not have this request.
    report: bool | None = None
    # The rule that was used, if one fits.
    rule: Rule | None = None
    # What the requests that the callback yields get as well. See ``inherit``.
    passed_on: dict[str, Any] | None = None


# These describe one page, so they are never passed on.
NOT_PASSED_ON = ("key", "note")


class Policy:
    """Combines the settings, the rules and ``request.meta["blackbox"]``.

    Metadata wins over the first rule that fits, and that wins over the settings,
    one option at a time. Neither can change the safety limits: redaction, body
    size and content types.
    """

    def __init__(self, config: Config) -> None:
        self._config = config
        self._defaults = Decision(config.record, config.body, config.sample)
        self._has_domain_rules = any(rule.domain for rule in config.rules)
        self._has_warned = False
        self._has_warned_about_redact = False

    def decide(
        self,
        meta_value: Any = None,
        *,
        url: str = "",
        callback: str = "",
        earlier: Decision | None = None,
    ) -> Decision:
        """The decision for a request, given its ``blackbox`` meta value.

        ``earlier`` is the one for the attempt that this request continues. A
        redirect leads to another URL, but its rule stays the same.
        """
        if meta_value is None and not self._config.rules:
            return self._defaults
        options = self._read_meta(meta_value)
        if earlier is not None:
            rule = earlier.rule
        else:
            rule = self._find_rule(callback, url, options)
        values = options if rule is None else rule.options | options
        # Looked up in the original value, because a mistake in "redact" removes all
        # options. Then the children must not be recorded either.
        has_inherit = isinstance(meta_value, dict) and meta_value.get("inherit") is True
        values.pop("inherit", None)
        return replace(
            self._defaults,
            **values,
            rule=rule,
            passed_on=_without_own(meta_value) if has_inherit else None,
        )

    def _read_meta(self, value: Any) -> dict[str, Any]:
        if value is None:
            return {}
        options = expand_short_form(value)
        if options is None:
            self._warn(f"{value!r} is not True, False, a level or a dict")
            return {}
        return self._read_options(options)

    def _find_rule(
        self, callback: str, url: str, options: dict[str, Any]
    ) -> Rule | None:
        address = options.get("key") or url
        tags = options.get("tags", ())
        host = host_of(url) if self._has_domain_rules else ""
        fitting = (
            rule
            for rule in self._config.rules
            if rule.fits(callback, host, address, tags)
        )
        return next(fitting, None)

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
            if name not in META_OPTIONS:
                self._warn(f"unknown option {name!r}")
                continue
            try:
                valid[name] = META_OPTIONS[name](value)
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


def expand_short_form(value: Any) -> dict[Any, Any] | None:
    """The options that a ``blackbox`` meta value stands for, if it can be one."""
    if value is True:
        return {"record": RecordLevel.FULL.value, "body": BodyMode.ALL.value}
    if value is False:
        return {"record": RecordLevel.NONE.value}
    if isinstance(value, str):
        return {"record": value}
    return value if isinstance(value, dict) else None


def with_inherited(passed_on: dict[str, Any], own: Any) -> dict[Any, Any] | None:
    """The options of a request, with those of its parent added.

    Its own ones win, but what the parent hides stays hidden. The result is None
    if the own value is a mistake, which is reported later.
    """
    options = {} if own is None else expand_short_form(own)
    if options is None:
        return None
    # A copy, because the spider can change a list in one of them later.
    merged = deepcopy(passed_on) | options
    if "redact" not in passed_on:
        return merged
    try:
        hidden = META_OPTIONS["redact"](passed_on["redact"])
    except (TypeError, ValueError):
        # It is not known what to hide, so this request must not be recorded either.
        return merged | {"redact": passed_on["redact"]}
    try:
        hidden += META_OPTIONS["redact"](options.get("redact", ()))
    except (TypeError, ValueError):
        return merged
    return merged | {"redact": list(dict.fromkeys(hidden))}


def _without_own(value: dict[str, Any]) -> dict[str, Any]:
    return {name: given for name, given in value.items() if name not in NOT_PASSED_ON}
