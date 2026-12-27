"""The entry point that users add to the ADDONS setting."""

from __future__ import annotations

from scrapy.settings import BaseSettings

from scrapy_blackbox.config import (
    Config,
    is_enabled,
    warn_about_unknown_settings,
)
from scrapy_blackbox.middleware import RecorderSpiderMiddleware
from scrapy_blackbox.ordering import spider_side_order


class Addon:
    """Installs the recorder when ``BLACKBOX_ENABLED`` is true.

    A setting with a value that is not allowed stops the spider at startup.
    """

    def update_settings(self, settings: BaseSettings) -> None:
        if not is_enabled(settings):
            return
        warn_about_unknown_settings(settings)
        Config.from_settings(settings)
        settings.setdefault_in_component_priority_dict(
            "SPIDER_MIDDLEWARES", RecorderSpiderMiddleware, spider_side_order(settings)
        )
