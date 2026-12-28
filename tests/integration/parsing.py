"""Callbacks in several styles. Lines with "BROKEN" have a selector without a match."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

from scrapy import Request
from scrapy.http import Response
from scrapy.loader import ItemLoader

from tests.crawling import SiteSpider


def read_price(response: Response) -> str | None:
    return response.css(".price-old::text").get()  # BROKEN


class WorkingSpider(SiteSpider):
    async def parse(self, response: Response) -> AsyncIterator[Any]:
        yield {"name": "Relay", "price": "9.50"}


class HelperSpider(SiteSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        yield {"name": response.css(".name::text").get(), "price": read_price(response)}


class AsyncSpider(SiteSpider):
    async def parse(self, response: Response) -> AsyncIterator[Any]:
        price = response.xpath("//i[@class='price']/text()").get()  # BROKEN
        yield {"name": response.css(".name::text").get(), "price": price}


class LoaderSpider(SiteSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        loader = ItemLoader(item={"price": None}, selector=response.selector)  # type: ignore[attr-defined]
        loader.add_css("name", ".name::text")
        loader.add_css("price", ".price-old::text")  # BROKEN
        yield {"name": "Relay", "price": loader.load_item()["price"]}


class CatalogSpider(SiteSpider):
    """Two good products and one without a price."""

    optional_note = True

    async def start(self) -> AsyncIterator[Any]:
        for number in range(1, 4):
            yield Request(
                self.site.url(f"/p/{number}"),
                self.parse_product,
                cb_kwargs={"number": number},
                meta={"blackbox": {"tags": [f"tag-{number}"]}},
            )

    def parse_product(self, response: Response, number: int) -> Iterator[Any]:
        query = ".gone::text" if number == 3 else ".price::text"
        response.css(".note::text").get()
        yield {"number": number, "price": response.css(query).get()}
        yield Request(self.site.url(f"/next/{number}"), self.parse_next)

    def parse_next(self, response: Response) -> Iterator[Any]:
        yield {"price": "1.00"}


class RepairedCatalogSpider(CatalogSpider):
    def parse_product(self, response: Response, number: int) -> Iterator[Any]:
        yield {"number": number, "price": response.css(".price::text").get()}
        yield Request(self.site.url(f"/next/{number}"), self.parse_next)


class LostLinkSpider(RepairedCatalogSpider):
    def parse_product(self, response: Response, number: int) -> Iterator[Any]:
        (item, _) = super().parse_product(response, number)
        yield item
