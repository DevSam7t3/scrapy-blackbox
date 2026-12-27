"""Finds the outermost positions in a chain of Scrapy components."""

from __future__ import annotations

from scrapy.settings import BaseSettings

# Scrapy's own spider middlewares end at 1000.
MINIMUM_SPIDER_SIDE_ORDER = 1100


def spider_side_order(settings: BaseSettings) -> int:
    """A spider middleware order that is closer to the spider than any other.

    There, items look exactly as the callback yielded them.
    """
    orders = _configured_orders(settings, "SPIDER_MIDDLEWARES")
    return max(MINIMUM_SPIDER_SIDE_ORDER, *(order + 1 for order in orders))


def engine_side_order(settings: BaseSettings, setting: str) -> int:
    """An order that is closer to the engine than any other in the setting."""
    return min(0, *(order - 1 for order in _configured_orders(settings, setting)))


def _configured_orders(settings: BaseSettings, setting: str) -> list[int]:
    components = settings.get_component_priority_dict_with_base(setting)
    # An order of None disables a component. The 0 keeps the list from being empty.
    return [0, *(int(order) for order in components.values() if order is not None)]
