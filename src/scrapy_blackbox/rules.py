"""Rules choose options by the callback, address or tag of a request."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from scrapy_blackbox.options import RULE_OPTIONS

MATCHERS = ("callback", "url", "domain", "tag")


@dataclass(frozen=True, slots=True)
class Rule:
    """All matchers that are set must fit."""

    callback: str | None = None
    # Searched in the key of the page, or else in its URL.
    url: re.Pattern[str] | None = None
    # Its subdomains fit too.
    domain: str | None = None
    tag: str | None = None
    options: dict[str, Any] = field(default_factory=dict)

    def fits(self, callback: str, host: str, address: str, tags: Iterable[str]) -> bool:
        """``address`` is the key of the page, or its URL if it has none."""
        return (
            self.callback in (None, callback)
            and (self.url is None or self.url.search(address) is not None)
            and (self.domain is None or _is_in_domain(host, self.domain))
            and (self.tag is None or self.tag in tags)
        )


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return ""


def _is_in_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def read_rules(value: Any) -> tuple[Rule, ...]:
    """Raise ``ValueError`` with the first mistake, if there is one."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("a list of rules")
    return tuple(_read_rule(number, rule) for number, rule in enumerate(value, start=1))


def _read_rule(number: int, value: Any) -> Rule:
    def mistake(text: str) -> ValueError:
        return ValueError(f"a list of correct rules (rule {number}: {text})")

    if not isinstance(value, dict):
        raise mistake("it is not a dict")
    if not value.keys() & set(MATCHERS):
        raise mistake(f"it needs at least one of {', '.join(MATCHERS)}")
    matchers: dict[str, Any] = {}
    options: dict[str, Any] = {}
    for name, given in value.items():
        if name in MATCHERS:
            if not isinstance(given, str) or not given.strip():
                raise mistake(f"{name!r} needs a text")
            matchers[name] = given if name == "url" else given.strip()
        elif name in RULE_OPTIONS:
            try:
                options[name] = RULE_OPTIONS[name](given)
            except (TypeError, ValueError):
                raise mistake(f"{given!r} is not allowed for {name!r}") from None
        else:
            known = ", ".join((*MATCHERS, *RULE_OPTIONS))
            raise mistake(f"unknown name {name!r}. Known are {known}")
    if "url" in matchers:
        try:
            matchers["url"] = re.compile(matchers["url"])
        except (re.error, OverflowError, RecursionError) as error:
            raise mistake(
                f"{value['url']!r} is not a regular expression, {error}"
            ) from None
    if "domain" in matchers:
        matchers["domain"] = domain = _read_domain(matchers["domain"])
        if not domain:
            raise mistake(f"{value['domain']!r} is not a domain")
    return Rule(**matchers, options=options)


def _read_domain(text: str) -> str:
    """The domain as Scrapy writes it in a URL, or an empty text for a mistake."""
    # Subdomains fit anyway.
    domain = text.removeprefix("*.").strip(".").lower()
    if not re.fullmatch(r"[^\s/:?#*@]+", domain):
        return ""
    try:
        return domain.encode("idna").decode("ascii")
    except UnicodeError:
        return ""
