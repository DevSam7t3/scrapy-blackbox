"""Turns a recording into one HTML file that works without a server."""

from scrapy_blackbox.report.build import write_report
from scrapy_blackbox.report.collect import ReportOptions

__all__ = ["ReportOptions", "write_report"]
