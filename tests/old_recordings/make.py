"""Record the small crawl of this folder with an installed version.

Before a release, add its recording if the format has changed:

    python -m tests.old_recordings.make 0.4.0
"""

from __future__ import annotations

import platform
import sqlite3
import sys
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from scrapy import Request, Spider
from scrapy.crawler import AsyncCrawlerProcess
from scrapy.http import HtmlResponse, Response, TextResponse

SITE = "http://shop.example"
PRODUCT = (
    "<title>Relay {0}</title>"
    '<div class="product"><h1>Relay {0}</h1><p class="{1}">9.50</p></div>'
)
PAGES = {
    "/list": "".join(f"<a href=/p/{number}>{number}</a>" for number in (1, 2, 3, 1)),
    "/p/1": PRODUCT.format(1, "price"),
    "/p/2": PRODUCT.format(2, "cost"),
    "/p/3": PRODUCT.format(3, "price"),
    "/stock": "<b>5</b>",
}


class OfflineHandler:
    lazy = False

    async def download_request(self, request: Request) -> Response:
        page = PAGES.get(request.url.removeprefix(SITE))
        return HtmlResponse(
            request.url,
            status=404 if page is None else 200,
            body=page or "<title>Gone</title>",
            encoding="utf-8",
            request=request,
        )

    async def close(self) -> None:
        pass


class ShopSpider(Spider):
    name = "shop"

    async def start(self) -> AsyncIterator[Any]:
        yield Request(f"{SITE}/list", headers={"Authorization": "secret"})

    def parse(self, response: Response) -> Iterator[Any]:
        assert isinstance(response, TextResponse)
        yield from response.follow_all(css="a", callback=self.parse_product)
        yield response.follow("/gone", self.parse_product)

    async def parse_product(self, response: Response) -> AsyncIterator[Any]:
        if response.url.endswith("3"):
            raise ValueError("unexpected page")
        assert self.crawler.engine is not None
        stock = await self.crawler.engine.download_async(Request(f"{SITE}/stock"))
        yield {
            "name": response.css("h1::text").get(),
            "price": response.css(".price::text").get(),
            "stock": stock.css("b::text").get(),
        }


def make(version: str) -> None:
    # Nothing about the computer belongs in the repository.
    platform.node = lambda: "example"
    here = Path(__file__).parent
    with tempfile.TemporaryDirectory() as folder:
        process = AsyncCrawlerProcess(
            {
                "ADDONS": {"scrapy_blackbox.Addon": 500},
                "BLACKBOX_ENABLED": True,
                "BLACKBOX_DIR": folder,
                "BLACKBOX_BODY": "all",
                "BLACKBOX_REQUIRED_FIELDS": {"*": ["price"]},
                "DOWNLOAD_HANDLERS": {"http": OfflineHandler},
                "TELNETCONSOLE_ENABLED": False,
            }
        )
        process.crawl(ShopSpider)
        process.start()
        (path,) = Path(folder).rglob("*.db")
        with closing(sqlite3.connect(path)) as connection:
            hide_paths(connection, folder)
            connection.execute("VACUUM INTO ?", [str(here / f"{version}.db")])


def hide_paths(connection: sqlite3.Connection, folder: str) -> None:
    connection.execute("UPDATE run SET git_commit = NULL, pid = 1")
    libraries = str(Path(sys.prefix))
    project = str(Path(__file__).parent.parent.parent)
    for old, new in (
        (folder, "/project/blackbox"),
        (libraries, "/project/.venv"),
        (project, "/project"),
    ):
        for table, column in (("run", "settings_json"), ("errors", "traceback")):
            connection.execute(
                f"UPDATE {table} SET {column} = replace({column}, ?, ?)", (old, new)
            )
    connection.commit()


if __name__ == "__main__":
    make(sys.argv[1])
