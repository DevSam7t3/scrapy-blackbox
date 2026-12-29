"""Reads and checks the ``BLACKBOX_*`` settings."""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Self, TypeVar

from scrapy.settings import BaseSettings
from scrapy.utils.project import data_path

from scrapy_blackbox.options import (
    BodyMode,
    RecordLevel,
    ReportMode,
    clean_names,
    clean_names_to_hide,
)
from scrapy_blackbox.redact import Redactor
from scrapy_blackbox.rules import Rule, read_rules

logger = logging.getLogger(__name__)

T = TypeVar("T")
E = TypeVar("E", bound=StrEnum)

PREFIX = "BLACKBOX_"

# Settings that replay sets by itself. Users do not configure them.
INTERNAL_SETTINGS = frozenset(
    {
        "BLACKBOX_REPLAY",
        "BLACKBOX_REPLAY_SESSION",
        "BLACKBOX_REPLAY_SPIDER_MIDDLEWARES",
    }
)

DEFAULT_CONTENT_TYPES = (
    "text/*",
    "application/json",
    "application/*+json",
    "application/xml",
    "application/*+xml",
)


@dataclass(frozen=True, slots=True)
class Config:
    """The checked settings of one crawl. The defaults are the documented ones."""

    record: RecordLevel = RecordLevel.FULL
    body: BodyMode = BodyMode.SMART
    sample: float = 0.01
    first_n: int = 20
    rules: tuple[Rule, ...] = ()
    required_fields: dict[str, tuple[str, ...]] = field(default_factory=dict)
    watch_fields: bool = True
    watch_items: bool = True
    ignore_fields: tuple[str, ...] = ()
    empty_is_failure: bool = True
    dir: str = "blackbox"
    export_uri: str | None = None
    keep_runs: int = 10
    max_body_kb: int = 5120
    max_run_mb: int = 500
    buffer_mb: int = 64
    content_types: tuple[str, ...] = DEFAULT_CONTENT_TYPES
    report: ReportMode = ReportMode.OFF
    report_max_mb: int = 25
    report_bodies: bool = True
    redact_headers: tuple[str, ...] = ()
    redact_params: tuple[str, ...] = ()
    redact_meta: tuple[str, ...] = ()

    @classmethod
    def from_settings(cls, settings: BaseSettings) -> Self:
        """Read every setting that is present.

        Raises ``ValueError``, naming the setting, if a value is not allowed.
        """
        values: dict[str, Any] = {}
        for name, parse in _PARSERS.items():
            setting = PREFIX + name.upper()
            if settings.get(setting) is None:
                continue
            try:
                values[name] = parse(settings, setting)
            except (TypeError, ValueError) as error:
                # A list of rules can be long, and a URI can have a login.
                is_private = name in ("rules", "export_uri")
                given = "" if is_private else f", not {settings.get(setting)!r}"
                raise ValueError(f"{setting} must be {error}{given}") from None
        return cls(**values)

    def redactor(self) -> Redactor:
        return Redactor(self.redact_headers, self.redact_params, self.redact_meta)


def recordings_folder(config: Config) -> Path:
    """The folder that holds one folder for each spider."""
    try:
        return Path(data_path(config.dir))
    except FileExistsError:
        # Several spiders started at once in a new project, and another one was
        # faster to create the .scrapy folder. Scrapy does not expect that.
        return Path(data_path(config.dir))


def is_enabled(settings: BaseSettings) -> bool:
    try:
        return settings.getbool("BLACKBOX_ENABLED")
    except (TypeError, ValueError):
        value = settings.get("BLACKBOX_ENABLED")
        raise ValueError(
            f"BLACKBOX_ENABLED must be True or False, not {value!r}"
        ) from None


def warn_about_unknown_settings(settings: BaseSettings) -> None:
    known = {PREFIX + name.upper() for name in _PARSERS} | {"BLACKBOX_ENABLED"}
    for name in sorted(map(str, settings)):
        if name.startswith(PREFIX) and name not in known | INTERNAL_SETTINGS:
            logger.warning("Unknown setting %s. It has no effect.", name)


# Each parser reads one setting. The message of the error it raises completes
# the sentence "BLACKBOX_X must be ...".
Parser = Callable[[BaseSettings, str], Any]


def _choice(options: type[E]) -> Parser:
    def parse(settings: BaseSettings, name: str) -> E:
        try:
            return options(settings.get(name))
        except ValueError:
            allowed = ", ".join(repr(str(option)) for option in options)
            raise ValueError(f"one of {allowed}") from None

    return parse


def _whole_number(minimum: int) -> Parser:
    def parse(settings: BaseSettings, name: str) -> int:
        value = settings.get(name)
        try:
            number = int(value)
            is_whole = not isinstance(value, bool) and number == float(value)
        except (TypeError, ValueError, OverflowError):
            is_whole = False
        if not is_whole or number < minimum:
            raise ValueError(f"a whole number of {minimum} or more")
        return number

    return parse


def _share(settings: BaseSettings, name: str) -> float:
    value = settings.get(name)
    try:
        number = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        number = math.nan
    # This comparison is also false for NaN.
    if not 0 <= number <= 1:
        raise ValueError("a number from 0 to 1")
    return number


def _boolean(settings: BaseSettings, name: str) -> bool:
    try:
        return settings.getbool(name)
    except (TypeError, ValueError):
        raise ValueError("True or False") from None


def _names_to_hide(settings: BaseSettings, name: str) -> tuple[str, ...]:
    return clean_names_to_hide(_names(settings, name))


def _names(settings: BaseSettings, name: str) -> tuple[str, ...]:
    value = settings.get(name)
    try:
        if isinstance(value, str) and value.lstrip().startswith("["):
            value = json.loads(value)
        elif isinstance(value, str):
            # The command line can only pass text, such as "price,sku".
            value = [part for part in value.split(",") if part.strip()]
        return clean_names(value)
    except (TypeError, ValueError):
        raise ValueError("a list of names") from None


def _names_by_class(settings: BaseSettings, name: str) -> dict[str, tuple[str, ...]]:
    try:
        value = settings.getdict(name)
        return {
            clean_names([item_class])[0]: clean_names(fields)
            for item_class, fields in value.items()
        }
    except (TypeError, ValueError):
        raise ValueError('a dict such as {"ProductItem": ["price"]}') from None


def _folder(settings: BaseSettings, name: str) -> str:
    value = settings.get(name)
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError("the path of a folder")
    return str(Path(value).expanduser())


def _rules(settings: BaseSettings, name: str) -> tuple[Rule, ...]:
    value = settings.get(name)
    if isinstance(value, str):
        # From the command line.
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("a list of rules, or the same as JSON") from None
    return read_rules(value)


def _export_uri(settings: BaseSettings, name: str) -> str | None:
    value = settings.get(name)
    if isinstance(value, Path):
        value = str(value)
    if not isinstance(value, str):
        raise ValueError("the URI or path of a file")
    if not value.strip():
        # Such as a variable of the environment that is not set.
        return None
    known = ("%(spider)s", "%(run_id)s", "%(time)s")
    if any(text not in known for text in re.findall(r"%\([^)]*\).?", value)):
        raise ValueError(
            "a URI with no placeholders but %(spider)s, %(run_id)s and %(time)s"
        )
    return value.strip()


_PARSERS: dict[str, Parser] = {
    "record": _choice(RecordLevel),
    "body": _choice(BodyMode),
    "sample": _share,
    "first_n": _whole_number(0),
    "rules": _rules,
    "required_fields": _names_by_class,
    "watch_fields": _boolean,
    "watch_items": _boolean,
    "ignore_fields": _names,
    "empty_is_failure": _boolean,
    "dir": _folder,
    "export_uri": _export_uri,
    "keep_runs": _whole_number(1),
    "max_body_kb": _whole_number(0),
    "max_run_mb": _whole_number(1),
    "buffer_mb": _whole_number(1),
    "content_types": _names,
    "report": _choice(ReportMode),
    "report_max_mb": _whole_number(1),
    "report_bodies": _boolean,
    "redact_headers": _names_to_hide,
    "redact_params": _names_to_hide,
    "redact_meta": _names_to_hide,
}
