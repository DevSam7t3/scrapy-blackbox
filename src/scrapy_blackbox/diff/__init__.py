"""Compares a page that lacks a value with one that has it."""

from scrapy_blackbox.diff.compare import Cause, Comparison, Finding, compare
from scrapy_blackbox.diff.examples import (
    Example,
    find_bad,
    find_good,
    more_bad,
    more_good,
)
from scrapy_blackbox.diff.suggest import Suggestion, suggest

__all__ = [
    "Cause",
    "Comparison",
    "Example",
    "Finding",
    "Suggestion",
    "compare",
    "find_bad",
    "find_good",
    "more_bad",
    "more_good",
    "suggest",
]
