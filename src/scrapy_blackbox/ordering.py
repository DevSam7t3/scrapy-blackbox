"""Finds the outermost positions in a chain of Scrapy components."""

from __future__ import annotations

from scrapy.settings import BaseSettings


def order_before_all(settings: BaseSettings, setting: str) -> int:
    """The end of the chain that is nearest to the engine."""
    return min(0, *(order - 1 for order in _configured_orders(settings, setting)))


def order_after_all(settings: BaseSettings, setting: str) -> int:
    """The end that is nearest to the spider or the downloader."""
    return max(order + 1 for order in _configured_orders(settings, setting))


def _configured_orders(settings: BaseSettings, setting: str) -> list[int]:
    components = settings.get_component_priority_dict_with_base(setting)
    # An order of None disables a component. The 0 keeps the list from being empty.
    return [0, *(int(order) for order in components.values() if order is not None)]
