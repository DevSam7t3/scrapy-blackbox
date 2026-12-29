"""Compares what two responses say about themselves in their headers."""

from __future__ import annotations

import json
from dataclasses import dataclass

from scrapy_blackbox.diff.examples import Example
from scrapy_blackbox.diff.tree import one_space
from scrapy_blackbox.redact import REDACTED

# Protections that say in a header when they answer instead of the site:
# https://developers.cloudflare.com/cloudflare-challenges/challenge-types/challenge-pages/detect-response/
# https://docs.aws.amazon.com/waf/latest/developerguide/waf-captcha-and-challenge-actions.html
CHECKS_FOR_ROBOTS = {
    "cf-mitigated": {"challenge"},
    "x-amzn-waf-action": {"captcha", "challenge"},
}

# Many others change with each response, and say nothing about the page.
COMPARED = ("content-type", "server", *CHECKS_FOR_ROBOTS)


@dataclass(frozen=True, slots=True)
class HeaderChange:
    """A header that differs between two pages. It is empty for one that lacks it."""

    name: str
    good: str
    bad: str

    @property
    def robot_check(self) -> str:
        """The word that announces a check for robots on the bad page only, or nothing.

        It is one of the known words, and never other text that a website sends.
        """
        known = CHECKS_FOR_ROBOTS.get(self.name, set())
        if known & _parts(self.good):
            return ""
        return next(iter(sorted(known & _parts(self.bad))), "")


def compare_headers(good: Example, bad: Example) -> list[HeaderChange]:
    good_headers, bad_headers = _headers(good), _headers(bad)
    if good_headers is None or bad_headers is None:
        return []
    changes = (
        HeaderChange(name, good_headers.get(name, ""), bad_headers.get(name, ""))
        for name in COMPARED
    )
    return [
        each
        for each in changes
        if _normal(each.good) != _normal(each.bad)
        # The settings of the recorder changed, and not the site.
        and REDACTED not in each.good + each.bad
    ]


def _parts(value: str) -> set[str]:
    """A header that is sent twice has two parts."""
    return {part.strip().casefold() for part in value.split(",")}


def _normal(value: str) -> str:
    """Without what makes no difference, as in "text/html;charset=UTF-8"."""
    return value.casefold().replace(" ", "")


def _headers(example: Example) -> dict[str, str] | None:
    """The headers of a page, or None if they were not saved.

    They only add to the answer, so damaged ones are no reason to stop.
    """
    try:
        saved = json.loads(example.page.get("headers_json") or "null")
    except (ValueError, RecursionError):
        return None
    if not isinstance(saved, dict):
        return None
    return {
        name.casefold(): one_space(", ".join(values))
        for name, values in saved.items()
        if isinstance(values, list) and all(isinstance(v, str) for v in values)
    }
