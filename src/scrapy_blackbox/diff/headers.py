"""Compares what two responses say about themselves in their headers."""

from __future__ import annotations

import json
from dataclasses import dataclass

from scrapy_blackbox.diff.examples import Example
from scrapy_blackbox.diff.tree import one_space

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
    def is_check_for_robots(self) -> bool:
        return self.bad.casefold() in CHECKS_FOR_ROBOTS.get(self.name, ())


def compare_headers(good: Example, bad: Example) -> list[HeaderChange]:
    good_headers, bad_headers = _headers(good), _headers(bad)
    if good_headers is None or bad_headers is None:
        return []
    changes = (
        HeaderChange(name, good_headers.get(name, ""), bad_headers.get(name, ""))
        for name in COMPARED
    )
    return [each for each in changes if each.good.casefold() != each.bad.casefold()]


def _headers(example: Example) -> dict[str, str] | None:
    """The headers of a page, or None if they were not saved."""
    text = example.page.get("headers_json")
    if text is None:
        return None
    return {
        name.casefold(): one_space(", ".join(values))
        for name, values in json.loads(text).items()
    }
