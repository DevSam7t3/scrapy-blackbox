"""The entry point that users add to the ADDONS setting."""

from __future__ import annotations

from scrapy.settings import BaseSettings

from scrapy_blackbox.middleware import RecorderSpiderMiddleware

# Scrapy's own spider middlewares end at 1000. A higher order is closer to the
# spider, so the recorder sees items exactly as the callback yielded them.
RECORDER_ORDER = 1100


class Addon:
    """Installs the recorder when ``BLACKBOX_ENABLED`` is true."""

    def update_settings(self, settings: BaseSettings) -> None:
        if settings.getbool("BLACKBOX_ENABLED"):
            settings.setdefault_in_component_priority_dict(
                "SPIDER_MIDDLEWARES", RecorderSpiderMiddleware, RECORDER_ORDER
            )
