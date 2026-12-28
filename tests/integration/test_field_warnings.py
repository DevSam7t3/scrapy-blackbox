"""Warnings about fields that are suddenly empty, over several runs."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from scrapy import Request
from scrapy.http import Response

from tests.commands import execute
from tests.conftest import Crawl
from tests.crawling import SiteSpider, offline
from tests.integration.conftest import recorder_settings, recordings
from tests.recordings import query

PAGES = 100
KEY = "blackbox/dropped_field/parse/dict/price"


class ShopSpider(SiteSpider):
    """One product on each page. The first ones have a price."""

    with_price: ClassVar[int] = 98
    pages: ClassVar[int] = PAGES

    async def start(self) -> AsyncIterator[Any]:
        for number in range(self.pages):
            yield Request(f"http://shop.example/{number}")

    def parse(self, response: Response) -> Iterator[Any]:
        number = int(response.url.rpartition("/")[2])
        yield {"number": number + 1, "price": 5 if number < self.with_price else None}


Run = Callable[..., tuple[Path, dict[str, Any]]]


@pytest.fixture
def run(crawl: Crawl, tmp_path: Path) -> Run:
    """Crawl the shop, and return the recording and Scrapy's statistics."""
    numbers = iter(range(100))

    def start(with_price: int, pages: int = PAGES, **settings: Any) -> Any:
        spider = type("Shop", (ShopSpider,), {"with_price": with_price, "pages": pages})
        known = set(recordings(tmp_path))
        result = crawl(spider, recorder_settings(tmp_path) | offline() | settings)
        (path,) = set(recordings(tmp_path)) - known
        # Runs in the same second have names in random order.
        path = path.rename(path.with_name(f"2020-{next(numbers):02}.db"))
        return path, result.stats

    return start


def warnings_in(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("scrapy_blackbox") and record.levelno > logging.INFO
    ]


def test_a_price_that_disappears_is_reported(
    run: Run, caplog: pytest.LogCaptureFixture
) -> None:
    _, first = run(98)
    assert warnings_in(caplog) == []

    path, broken = run(3, BLACKBOX_BODY="smart", BLACKBOX_SAMPLE=0)
    examples = query(path, "SELECT * FROM pages WHERE reasons_json LIKE '%field_drop%'")

    assert KEY not in first
    assert (broken[KEY], broken["blackbox/field_warnings"]) == (3, 1)
    message, hint = warnings_in(caplog)
    assert '"price" was filled in 3% of 100 dict items of parse, normally in' in message
    assert "98%" in message
    assert "scrapy blackbox accept site" in hint
    # 97 pages have no price, but one broken selector must not fill the disk.
    assert len(examples) == 50
    assert {page["body_state"] for page in examples} == {"saved"}


def test_a_broken_run_never_becomes_normal(run: Run) -> None:
    run(98)

    assert [run(3)[1].get(KEY) for _ in range(3)] == [3, 3, 3]
    assert KEY not in run(98)[1]


def test_accept_stops_the_warning(run: Run, tmp_path: Path, capsys: Any) -> None:
    run(98)
    run(3)
    exit_code = execute(tmp_path, "accept", "site")
    output = capsys.readouterr().out

    assert exit_code == 0
    assert "Run 2020-01 is the new normal for site." in output
    assert "Watched from now on in parse, dict: number" in output
    assert KEY not in run(3)[1]
    # The price is back, so losing it again is news.
    run(100)
    assert run(3)[1][KEY] == 3


def test_a_chosen_run_can_be_accepted(run: Run, tmp_path: Path, capsys: Any) -> None:
    run(98)
    run(3)
    run(98)
    execute(tmp_path, "accept", "site", "--run", "2020-01", "--json")

    data = json.loads(capsys.readouterr().out)
    assert data["accepted_run"] == "2020-01"
    assert data["normal"][0]["fields"] == {"number": 1.0, "price": 0.98}


@pytest.mark.parametrize("arguments", [["nothing"], ["site", "--run", "3"]])
def test_there_must_be_a_run_to_accept(
    run: Run, tmp_path: Path, arguments: list[str]
) -> None:
    run(98)

    assert execute(tmp_path, "accept", *arguments) == 2


def test_the_first_run_says_that_it_learns(
    run: Run, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, "scrapy_blackbox"):
        run(98)
        assert "Learning which fields are normally filled" in caplog.text
        caplog.clear()
        run(98)
        assert "Learning" not in caplog.text


def test_small_test_runs_change_nothing(run: Run) -> None:
    run(98)

    assert KEY not in run(0, pages=5)[1]
    assert run(3)[1][KEY] == 3


def test_watching_can_be_turned_off(run: Run) -> None:
    run(98)
    path, stats = run(3, BLACKBOX_WATCH_FIELDS=False)

    assert KEY not in stats
    assert query(path, "SELECT * FROM pages WHERE reasons_json != '[]'") == []


def test_the_run_that_shows_what_is_normal_is_never_deleted(run: Run) -> None:
    good, _ = run(98)

    for _ in range(4):
        run(3, BLACKBOX_KEEP_RUNS=1)

    assert good.exists()


def test_the_commands_show_lost_fields(run: Run, tmp_path: Path, capsys: Any) -> None:
    run(98)
    run(3)
    execute(tmp_path, "runs", "site")
    listed = capsys.readouterr().out
    execute(tmp_path, "why", "site", "http://shop.example/50")
    explained = capsys.readouterr().out

    assert "often empty: price" in listed
    assert (
        'Result: item yielded, but "price" is empty, although earlier runs nearly '
        "always had it" in explained
    )


# Rules and inherited options in a real crawl


class CategorySpider(SiteSpider):
    async def start(self) -> AsyncIterator[Any]:
        options = {"record": "events", "tags": ["relays"], "note": "a", "inherit": True}
        yield Request("http://shop.example/list", meta={"blackbox": options})
        yield Request("http://cdn.example/image", self.parse_image)

    def parse(self, response: Response) -> Iterator[Any]:
        own = {"blackbox": {"record": "full"}}
        yield Request("http://shop.example/a", self.parse_product)
        yield Request("http://shop.example/b", self.parse_product, meta=own)
        assert own == {"blackbox": {"record": "full"}}

    def parse_product(self, response: Response) -> Iterator[Any]:
        yield {"options": response.meta["blackbox"]}

    def parse_image(self, response: Response) -> Iterator[Any]:
        yield {"a": 1}


def test_rules_and_inherited_options_in_a_crawl(crawl: Crawl, tmp_path: Path) -> None:
    rules = [
        {"domain": "cdn.example", "record": "none"},
        {"tag": "relays", "body": "none"},
    ]
    settings = recorder_settings(tmp_path) | offline() | {"BLACKBOX_RULES": rules}
    result = crawl(CategorySpider, settings)
    (path,) = recordings(tmp_path)
    rows = {
        row["url"].rpartition("/")[2]: (row["record_level"], row["tags_json"])
        for row in query(path, "SELECT * FROM requests")
    }

    assert rows == {
        "list": ("events", '["relays"]'),
        "a": ("events", '["relays"]'),
        "b": ("full", '["relays"]'),
    }
    states = query(path, "SELECT DISTINCT body_state FROM pages")
    assert states == [{"body_state": "off"}]
    passed_on = [item["options"] for item in result.items() if "options" in item]
    assert {"record": "events", "tags": ["relays"], "inherit": True} in passed_on
