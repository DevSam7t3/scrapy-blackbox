"""Compares a page that lacks a value with one that has it."""

from scrapy_blackbox.diff.compare import Cause, Comparison, compare
from scrapy_blackbox.diff.examples import Example, find_bad, find_good

__all__ = ["Cause", "Comparison", "Example", "compare", "find_bad", "find_good"]
