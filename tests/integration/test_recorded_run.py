"""What a recording says about a crawl in which many things happen."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request
from scrapy.exceptions import DropItem
from scrapy.http import Response

from scrapy_blackbox import Addon
from tests.conftest import Crawl
from tests.crawling import SiteSpider
from tests.integration.conftest import recorder_settings, recordings
from tests.recordings import query
from tests.server import Site, running_site

NOTHING_LISTENS_HERE = "http://127.0.0.1:1/"


class SampleSpider(SiteSpider):
    allowed_domains = ("127.0.0.1",)

    async def start(self) -> AsyncIterator[Any]:
        yield {"from": "start"}
        yield Request(self.site.url("/listing"), self.parse_listing)

    async def parse_listing(self, response: Response) -> AsyncIterator[Any]:
        for path in ("/flaky", "/redirect", "/crash", "/empty", "/dropped", "/broken"):
            yield Request(self.site.url(path), self.parse_product)
        yield Request(self.site.url("/missing"), self.parse_product)
        yield Request(self.site.url("/empty"), self.parse_product)
        yield Request(self.site.url("/offsite", host="localhost"))
        yield Request(self.site.url("/filtered"), meta={"filter": True})
        yield Request(NOTHING_LISTENS_HERE, errback=self.on_error)
        yield Request(self.site.url("/inline-page"), self.parse_inline)

    def parse_product(self, response: Response) -> Iterator[Any]:
        path = response.url.rpartition("/")[2]
        if path == "crash":
            raise ValueError("no price on this page")
        if path != "empty":
            yield {"from": path, "price": None if path == "dropped" else 9.5}

    async def parse_inline(self, response: Response) -> list[Any]:
        await Request(self.site.url("/inline-redirect-target"))
        inline = await Request(self.site.url("/redirect"))
        return [{"from": "inline", "url": inline.url}]

    async def on_error(self, failure: Any) -> list[Any]:
        await Request(self.site.url("/from-errback"))
        return [{"from": "errback"}]


class FilterRequests:
    async def process_spider_output(
        self, response: Response, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        async for output in result:
            if not (isinstance(output, Request) and output.meta.get("filter")):
                yield output


class Pipeline:
    def process_item(self, item: Any) -> Any:
        if item["from"] == "dropped":
            raise DropItem("no price")
        if item["from"] == "broken":
            raise RuntimeError("the database is down")
        return {**item, "checked": True}


@pytest.fixture(scope="module")
def sample(
    crawl_thread: Any, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Path]:
    """The recording of one crawl of the sample spider."""
    folder = tmp_path_factory.mktemp("sample")
    settings = recorder_settings(folder) | {
        "ITEM_PIPELINES": {Pipeline: 1},
        "SPIDER_MIDDLEWARES": {FilterRequests: 500},
        "RETRY_TIMES": 1,
    }
    with running_site() as site:
        crawl_thread.crawl(SampleSpider, settings, site=site)
        (path,) = recordings(folder)
        yield path


def request(path: Path, name: str, **conditions: Any) -> dict[str, Any]:
    """The only request whose URL ends with a name."""
    sql = "SELECT * FROM requests WHERE url LIKE ?"
    rows = query(path, sql, f"%{name}")
    (row,) = [r for r in rows if all(r[k] == v for k, v in conditions.items())]
    return row


def page(path: Path, name: str, **conditions: Any) -> dict[str, Any]:
    """The only page whose request has a URL that ends with a name."""
    sql = "SELECT * FROM pages WHERE request_id = ?"
    (row,) = query(path, sql, request(path, name, **conditions)["id"])
    return row


def test_requests_know_their_parent_and_root(sample: Path) -> None:
    listing = request(sample, "/listing")

    assert (listing["kind"], listing["parent_id"]) == ("start", None)
    for name in ("/crash", "/missing", "/inline-page"):
        child = request(sample, name)
        assert child["kind"] == "callback"
        assert child["parent_id"] == child["root_id"] == listing["id"]


def test_a_retry_is_a_second_attempt(sample: Path) -> None:
    first = request(sample, "/flaky", attempt=1)
    second = request(sample, "/flaky", attempt=2)

    assert (first["kind"], first["state"], first["http_status"]) == (
        "callback",
        "done",
        503,
    )
    assert (second["kind"], second["state"], second["http_status"]) == (
        "retry",
        "done",
        200,
    )
    assert second["parent_id"] == first["id"]
    assert second["root_id"] == request(sample, "/listing")["id"]


def test_a_redirect_points_to_the_request_before_it(sample: Path) -> None:
    before = request(sample, "/redirect", kind="callback")
    after = request(sample, "/product", parent_id=before["id"])

    assert (before["http_status"], before["state"]) == (302, "done")
    assert after["kind"] == "redirect"


def test_a_failed_download_shows_every_attempt(sample: Path) -> None:
    first = request(sample, NOTHING_LISTENS_HERE, attempt=1)
    last = request(sample, NOTHING_LISTENS_HERE, attempt=2)

    for attempt in (first, last):
        assert attempt["state"] == "failed"
        assert "Refused" in attempt["error_type"] or attempt["error_text"]
    assert json.loads(last["meta_json"])["retry_times"] == 1
    (error,) = query(sample, "SELECT * FROM errors WHERE request_id = ?", last["id"])
    assert error["stage"] == "download"


def test_requests_that_were_never_downloaded(sample: Path) -> None:
    empties = query(sample, "SELECT * FROM requests WHERE url LIKE '%/empty'")
    first = next(row for row in empties if row["state"] == "done")
    duplicate = next(row for row in empties if row["state"] == "dropped")

    assert request(sample, "/offsite")["state"] == "offsite"
    assert request(sample, "/filtered")["state"] == "yielded"
    assert duplicate["fingerprint"] == first["fingerprint"]


def test_inline_requests_belong_to_the_page_that_awaited_them(sample: Path) -> None:
    waiting = request(sample, "/inline-page")
    direct = request(sample, "/inline-redirect-target")
    before = request(sample, "/redirect", kind="inline")
    after = request(sample, "/product", parent_id=before["id"])

    assert direct["parent_id"] == before["parent_id"] == waiting["id"]
    assert direct["kind"] == "inline"
    assert after["kind"] == "redirect"
    assert {direct["state"], before["state"], after["state"]} == {"done"}
    assert page(sample, "/inline-redirect-target")["body_state"] == "saved"
    assert page(sample, "/product", parent_id=before["id"])["body_state"] == "saved"


def test_an_inline_request_of_an_errback_belongs_to_the_failed_request(
    sample: Path,
) -> None:
    failed = request(sample, NOTHING_LISTENS_HERE, attempt=2)

    assert request(sample, "/from-errback")["parent_id"] == failed["id"]


@pytest.mark.parametrize(
    ("name", "conditions", "reasons"),
    [
        ("/listing", {}, []),
        ("/flaky", {"attempt": 2}, []),
        ("/crash", {}, ["callback_error"]),
        ("/empty", {"state": "done"}, ["empty_output"]),
        ("/dropped", {}, ["item_dropped"]),
        ("/broken", {}, ["item_error"]),
        ("/missing", {}, ["http_error"]),
        ("/inline-page", {}, []),
    ],
)
def test_reasons_for_a_failure(
    sample: Path, name: str, conditions: dict[str, Any], reasons: list[str]
) -> None:
    row = page(sample, name, **conditions)

    assert json.loads(row["reasons_json"]) == reasons
    assert row["is_finished"]
    assert row["body_state"] == "saved"


def test_an_error_of_a_callback_is_saved_with_its_line(sample: Path) -> None:
    sql = "SELECT * FROM errors WHERE page_id = ?"
    (error,) = query(sample, sql, page(sample, "/crash")["id"])

    assert (error["stage"], error["type"]) == ("callback", "ValueError")
    assert error["message"] == "no price on this page"
    assert "in parse_product" in error["traceback"]


def test_items_know_how_they_ended(sample: Path) -> None:
    items = {
        json.loads(row["data_json"])["from"]: row
        for row in query(sample, "SELECT * FROM items")
    }

    assert {name: row["outcome"] for name, row in items.items()} == {
        "start": "scraped",
        "flaky": "scraped",
        "product": "scraped",
        "dropped": "dropped",
        "broken": "error",
        "inline": "scraped",
        "errback": "scraped",
    }
    assert items["dropped"]["reason"] == "DropItem: no price"
    assert items["broken"]["reason"] == "RuntimeError: the database is down"
    assert json.loads(items["flaky"]["final_json"])["checked"] is True
    assert items["flaky"]["pipeline_ms"] >= 0
    assert items["start"]["page_id"] is None
    failed = request(sample, NOTHING_LISTENS_HERE, attempt=2)
    assert items["errback"]["request_id"] == failed["id"]


def test_times_are_in_order(sample: Path) -> None:
    row = request(sample, "/crash")
    received = page(sample, "/crash")["t_received"]

    assert 0 < row["t_yielded"] <= row["t_scheduled"] <= row["t_reached"]
    assert row["t_reached"] <= row["t_left"] <= received
    assert row["latency"] > 0
    assert page(sample, "/listing")["callback_ms"] > 0


def test_the_run_and_its_field_counts(sample: Path) -> None:
    (run,) = query(sample, "SELECT * FROM run")
    counts = {
        (row["callback"], row["field"]): (row["items"], row["filled"])
        for row in query(sample, "SELECT * FROM field_stats")
    }

    assert (run["spider"], run["finish_reason"]) == ("site", "finished")
    assert run["started_at"] < run["finished_at"]
    assert json.loads(run["stats_json"])["item_scraped_count"] == 5
    assert counts["parse_product", "from"] == (4, 4)
    assert counts["parse_product", "price"] == (4, 3)


class DeepSpider(SiteSpider):
    """Follows four good pages, and then one that fails."""

    async def start(self) -> AsyncIterator[Any]:
        yield Request(self.site.url("/good-1"), cb_kwargs={"depth": 1})
        for number in range(5):
            url = self.site.url(f"/other-{number}")
            yield Request(url, self.parse_other)

    def parse(self, response: Response, depth: int) -> Iterator[Any]:
        if depth == 4:
            yield Request(self.site.url("/crash"), self.parse_other)
        else:
            url = self.site.url(f"/good-{depth + 1}")
            yield Request(url, cb_kwargs={"depth": depth + 1})

    def parse_other(self, response: Response) -> Iterator[Any]:
        if response.url.endswith("/crash"):
            raise ValueError
        yield {}


def saved_names(path: Path, table: str) -> list[str]:
    urls = [row["url"] for row in query(path, f"SELECT url FROM {table}")]
    return sorted(url.rpartition("/")[2] for url in urls)


def test_the_failures_level_keeps_the_chain_and_a_few_good_pages(
    crawl: Crawl, tmp_path: Path
) -> None:
    settings = {
        "BLACKBOX_RECORD": "failures",
        "BLACKBOX_FIRST_N": 1,
        "CONCURRENT_REQUESTS": 1,
    }
    result = crawl(DeepSpider, recorder_settings(tmp_path) | settings)
    (path,) = recordings(tmp_path)
    chain = ["crash", "good-1", "good-2", "good-3", "good-4"]
    pages = saved_names(path, "pages")
    example = next(name for name in pages if name.startswith("other"))

    assert saved_names(path, "requests") == sorted([*chain, example])
    # One good example of each callback, and the failure.
    assert pages == sorted(["crash", "good-1", example])
    assert {r["body_state"] for r in query(path, "SELECT * FROM pages")} == {"saved"}
    assert result.stats["blackbox/requests_only_counted"] == 3 + 4

    parent_id = request(path, "/crash")["parent_id"]
    for name in ("/good-4", "/good-3", "/good-2", "/good-1"):
        assert request(path, name)["id"] == parent_id
        assert request(path, name)["state"] == "done"
        parent_id = request(path, name)["parent_id"]
    assert parent_id is None


def test_a_missing_required_field_is_a_failure(crawl: Crawl, tmp_path: Path) -> None:
    class PriceSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"name": "Relay", "price": 0, "sku": ""}

    # The pipeline fills the field, but the callback did not.
    class FillSku:
        def process_item(self, item: Any) -> Any:
            return item | {"sku": "filled"}

    settings = recorder_settings(tmp_path) | {
        "BLACKBOX_REQUIRED_FIELDS": {"*": ["name", "price"], "dict": ["sku"]},
        "ITEM_PIPELINES": {FillSku: 1},
    }
    crawl(PriceSpider, settings)
    (path,) = recordings(tmp_path)

    (row,) = query(path, "SELECT reasons_json FROM pages")
    (item,) = query(path, "SELECT * FROM items")
    assert json.loads(row["reasons_json"]) == ["missing_field"]
    assert json.loads(item["missing_json"]) == ["sku"]


class ReplaceItems:
    """Drops the first item, and replaces the second."""

    async def process_spider_output(
        self, response: Response, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        async for item in result:
            if item["number"] == 1:
                yield {"number": 100}
            elif item["number"] > 1:
                yield item


def test_items_that_other_middlewares_remove_or_make(
    crawl: Crawl, tmp_path: Path
) -> None:
    class NumbersSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"number": 0}
            yield {"number": 1}
            again = {"number": 2}
            yield again
            yield again

    middlewares = {"SPIDER_MIDDLEWARES": {ReplaceItems: 500}}
    crawl(NumbersSpider, recorder_settings(tmp_path) | middlewares)
    (path,) = recordings(tmp_path)
    items = query(path, "SELECT * FROM items ORDER BY position IS NULL, position")

    assert [(r["position"], r["outcome"], r["link"]) for r in items] == [
        (0, "filtered", "item"),
        (1, "filtered", "item"),
        (2, "scraped", "item"),
        (3, "scraped", "item"),
        (None, "scraped", "page"),
    ]
    assert query(path, "SELECT is_finished, n_items FROM pages") == [
        {"is_finished": 1, "n_items": 4}
    ]


KILLED_SPIDER = """
import sys
from scrapy import Request, Spider
from scrapy.crawler import CrawlerProcess
from scrapy_blackbox import Addon

class EndlessSpider(Spider):
    name = "endless"

    async def start(self):
        yield Request(sys.argv[1], cb_kwargs={"number": 0})

    def parse(self, response, number):
        yield {"number": number}
        yield Request(
            f"{sys.argv[1]}?page={number + 1}", cb_kwargs={"number": number + 1}
        )

process = CrawlerProcess({
    "ADDONS": {Addon: 1},
    "BLACKBOX_ENABLED": True,
    "BLACKBOX_DIR": sys.argv[2],
    "LOG_LEVEL": "ERROR",
})
process.crawl(EndlessSpider)
process.start()
"""


def test_a_killed_process_leaves_a_readable_file(site: Site, tmp_path: Path) -> None:
    script = tmp_path / "endless.py"
    script.write_text(KILLED_SPIDER)
    process = subprocess.Popen(
        [sys.executable, str(script), site.url("/"), str(tmp_path)],
        env=os.environ | {"PYTHONPATH": "src"},
    )
    try:
        deadline = time.monotonic() + 30
        # Longer than the time between two commits.
        while site.hits["/"] < 20 or not recordings(tmp_path):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        time.sleep(1.5)
    finally:
        process.send_signal(signal.SIGKILL)
        process.wait()

    (path,) = recordings(tmp_path)
    (run,) = query(path, "SELECT * FROM run")
    assert run["finished_at"] is None
    assert len(query(path, "SELECT * FROM pages")) > 5
    assert query(path, "PRAGMA integrity_check") == [{"integrity_check": "ok"}]


def test_the_addon_can_be_named_by_its_path(crawl: Crawl, tmp_path: Path) -> None:
    assert Addon.__module__ == "scrapy_blackbox.addon"
    settings = recorder_settings(tmp_path) | {"ADDONS": {"scrapy_blackbox.Addon": 1}}

    crawl(SiteSpider, settings)

    assert len(recordings(tmp_path)) == 1
