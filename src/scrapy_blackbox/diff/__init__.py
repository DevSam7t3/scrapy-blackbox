"""Compares a page that lacks a value with one that has it."""

from scrapy_blackbox.diff.compare import Cause, Comparison, Finding, compare
from scrapy_blackbox.diff.examples import Example, find_bad, find_good

__all__ = [
    "Cause",
    "Comparison",
    "Example",
    "Finding",
    "compare",
    "find_bad",
    "find_good",
]
