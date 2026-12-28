"""Holds page bodies until it is decided whether to keep them."""

from __future__ import annotations

from scrapy_blackbox.outcomes import BodyState
from scrapy_blackbox.records import Page


class BodyBuffer:
    """Drops bodies when the waiting ones take too much memory.

    The oldest ones go first. Those of pages that are known to have failed go last, and
    only if they take even more, as in ``RunWriter``.
    """

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._max_bytes_of_failed = max_bytes + max_bytes // 2
        self._sizes: dict[Page, int] = {}
        # Pages move here when a search finds that they have failed.
        self._failed: dict[Page, int] = {}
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
        while victim := self._next_to_drop(self._waiting_bytes + bytes_elsewhere):
            self.release(victim)
            victim.body = None
            victim.body_state = BodyState.BUFFER_FULL
            dropped += 1
        return dropped

    def _next_to_drop(self, used_bytes: int) -> Page | None:
        if used_bytes <= self._max_bytes:
            return None
        while self._sizes:
            oldest = next(iter(self._sizes))
            if not oldest.has_failed:
                return oldest
            self._failed[oldest] = self._sizes.pop(oldest)
        if used_bytes <= self._max_bytes_of_failed:
            return None
        return next(iter(self._failed), None)

    def release(self, page: Page) -> None:
        for sizes in (self._sizes, self._failed):
            self._waiting_bytes -= sizes.pop(page, 0)

    def clear(self) -> None:
        self._sizes.clear()
        self._failed.clear()
        self._waiting_bytes = 0
