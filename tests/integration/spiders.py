"""Spiders that several integration tests share."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, ClassVar

from scrapy.http import Response

from tests.crawling import SiteSpider


class ProductSpider(SiteSpider):
    price_selector: ClassVar[str] = ".price::text"

    def parse(self, response: Response) -> Iterator[Any]:
        yield {
            "name": response.css(".name::text").get(),
            "price": response.css(self.price_selector).get(),
        }


class BrokenProductSpider(ProductSpider):
    price_selector = ".price-old::text"
