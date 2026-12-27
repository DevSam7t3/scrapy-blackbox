"""Holds page bodies until it is decided whether to keep them."""

from __future__ import annotations

from scrapy_blackbox.outcomes import BodyState
from scrapy_blackbox.records import Page


class BodyBuffer:
    """Drops the oldest bodies when the waiting ones take too much memory."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._sizes: dict[Page, int] = {}
        self._waiting_bytes = 0

    def add(self, page: Page, bytes_elsewhere: int) -> int:
        """Hold the body of a page, and return how many bodies were dropped.

        ``bytes_elsewhere`` share the same limit.
        """
        if page.body is None:
            return 0
        self._sizes[page] = len(page.body)
        self._waiting_bytes += len(page.body)
        dropped = 0
        while self._sizes and self._waiting_bytes + bytes_elsewhere > self._max_bytes:
            oldest = next(iter(self._sizes))
            self.release(oldest)
            oldest.body = None
            oldest.body_state = BodyState.BUFFER_FULL
            dropped += 1
        return dropped

    def release(self, page: Page) -> None:
        self._waiting_bytes -= self._sizes.pop(page, 0)

    def clear(self) -> None:
        self._sizes.clear()
        self._waiting_bytes = 0
