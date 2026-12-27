"""The entry point that users add to the ADDONS setting."""

from __future__ import annotations

from scrapy.settings import BaseSettings

from scrapy_blackbox.config import (
    Config,
    is_enabled,
    warn_about_unknown_settings,
)
from scrapy_blackbox.middlewares import (
    AttemptObserver,
    CallbackObserver,
    ItemObserver,
    OutputObserver,
    RequestObserver,
)
from scrapy_blackbox.ordering import order_after_all, order_before_all
from scrapy_blackbox.recorder import Recorder

SPIDER = "SPIDER_MIDDLEWARES"
DOWNLOADER = "DOWNLOADER_MIDDLEWARES"
PIPELINES = "ITEM_PIPELINES"


class Addon:
    """Installs the recorder when ``BLACKBOX_ENABLED`` is true.

    A setting with a value that is not allowed stops the spider at startup.
    """

    def update_settings(self, settings: BaseSettings) -> None:
        if not is_enabled(settings):
            return
        warn_about_unknown_settings(settings)
        Config.from_settings(settings)
        for setting, component, order in (
            ("EXTENSIONS", Recorder, 0),
            (SPIDER, OutputObserver, order_before_all(settings, SPIDER)),
            (SPIDER, CallbackObserver, order_after_all(settings, SPIDER)),
            (DOWNLOADER, RequestObserver, order_before_all(settings, DOWNLOADER)),
            (DOWNLOADER, AttemptObserver, order_after_all(settings, DOWNLOADER)),
            (PIPELINES, ItemObserver, order_before_all(settings, PIPELINES)),
        ):
            # Keeps the order of a component that the user listed by hand.
            settings.setdefault_in_component_priority_dict(setting, component, order)
