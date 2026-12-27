"""The entry point that users add to the ADDONS setting."""

from __future__ import annotations

from scrapy.settings import BaseSettings

from scrapy_blackbox.middleware import RecorderSpiderMiddleware
from scrapy_blackbox.ordering import spider_side_order


class Addon:
    """Installs the recorder when ``BLACKBOX_ENABLED`` is true."""

    def update_settings(self, settings: BaseSettings) -> None:
        if settings.getbool("BLACKBOX_ENABLED"):
            settings.setdefault_in_component_priority_dict(
                "SPIDER_MIDDLEWARES",
                RecorderSpiderMiddleware,
                spider_side_order(settings),
            )
