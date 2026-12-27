"""Reruns callbacks on recorded pages, without using the network."""

from scrapy_blackbox.replay.runner import replay
from scrapy_blackbox.replay.session import PageResult

__all__ = ["PageResult", "replay"]
