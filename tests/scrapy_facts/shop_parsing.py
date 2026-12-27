"""Parsing code in several styles, used to test selector tracking.

Every line that contains "BROKEN" holds a selector that matches nothing.
"""

from __future__ import annotations

from typing import Any

from itemloaders import ItemLoader
from scrapy.http import Response
from web_poet import WebPage, css_get, field


def plain_callback(response: Any) -> Any:
    return response.css(".price-old::text").get()  # BROKEN


def nested_selector(response: Any) -> Any:
    body = response.css("body")
    return body.xpath(".//h2").css("b").get()  # BROKEN


def chain_after_empty_result(response: Any) -> Any:
    missing = response.css("h1 b")  # BROKEN
    return missing.css("i").css("u").get()


def read_price(response: Any) -> Any:
    return response.xpath("//i[@class='price']").get()  # BROKEN


def helper_function(response: Any) -> Any:
    return read_price(response)


async def async_callback(response: Any) -> Any:
    return response.css(".price-old").get()  # BROKEN


def item_loader(response: Response) -> Any:
    loader = ItemLoader(item={}, selector=response.selector)  # type: ignore[attr-defined]
    loader.add_css("name", ".name::text")
    loader.add_css("price", ".price-old::text")  # BROKEN
    return loader.load_item()


class ShopPage(WebPage[dict[str, Any]]):
    @field
    def price(self) -> str | None:
        return self.css(".price-old::text").get()  # BROKEN


class DeclarativeShopPage(WebPage[dict[str, Any]]):
    """web-poet evaluates these selectors without parsel."""

    name = css_get(".name::text")
    price = css_get(".price-old::text")
