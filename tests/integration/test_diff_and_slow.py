"""``scrapy blackbox diff`` and ``slow``, with recordings of small crawls."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request
from scrapy.http import HtmlResponse, Response

from scrapy_blackbox.store.runs import (
    delete_run,
    list_runs,
    protected_runs,
    runs_to_delete,
)
from tests.commands import execute
from tests.conftest import Crawl
from tests.crawling import SiteSpider, offline
from tests.integration.conftest import recorder_settings

GOOD = """<title>{name}</title><div class="product"><h1>{name}</h1>
<p class="price">£{price}.50</p></div>"""
RENAMED = GOOD.replace('class="price"', 'class="cost"')
SCRIPT = """<title>{name}</title><div class="product"><h1>{name}</h1></div>
<script>price = "£{price}.50"</script>"""
SOLD_OUT = """<title>{name}</title><div class="product"><h1>{name}</h1>
<p class="price"></p></div>"""
BLOCKED = "<title>Are you human?</title><p>{name}{price}"


class ProductSpider(SiteSpider):
    n_pages = 3

    async def start(self) -> AsyncIterator[Any]:
        for number in range(self.n_pages):
            yield Request(f"http://shop.example/p/{number}")

    def parse(self, response: Response) -> Iterator[Any]:
        yield {
            "name": response.css("h1::text").get(),
            "price": response.css(".price::text").get(),
        }


def record(
    crawl: Crawl,
    folder: Path,
    html: str,
    headers: dict[str, str] | None = None,
    **settings: Any,
) -> None:
    def serve(request: Request) -> Response:
        number = request.url.rpartition("/")[2]
        body = html.format(name=f"Relay {number}", price=int(number) + 10)
        return HtmlResponse(
            request.url, headers=headers, body=body, encoding="utf-8", request=request
        )

    crawl(ProductSpider, recorder_settings(folder) | offline(serve) | settings)
    # The names of runs start with the time in seconds, and show which is newer.
    n_runs = len(list(folder.glob("site/*.db")))
    for path in folder.glob("site/2*.db"):
        path.rename(path.with_name(f"1{n_runs:07}-000000-{path.name[-9:]}"))


def result_of(capsys: Any, folder: Path, *arguments: str) -> dict[str, Any]:
    capsys.readouterr()
    assert execute(folder, "diff", "site", *arguments, "--json") == 1
    data: dict[str, Any] = json.loads(capsys.readouterr().out)
    return data


def test_a_renamed_class_with_a_protected_run_as_the_good_example(
    crawl: Crawl, tmp_path: Path, capsys: Any
) -> None:
    record(crawl, tmp_path, GOOD)
    (good_run,) = list_runs(tmp_path / "site")
    required: dict[str, Any] = {"BLACKBOX_REQUIRED_FIELDS": {"*": ["price"]}}
    for _ in range(3):
        record(crawl, tmp_path, RENAMED, **required)
    runs = list_runs(tmp_path / "site")
    assert good_run.path in protected_runs(runs)
    for run in runs_to_delete(runs, keep=1):
        delete_run(run)
    assert len(list_runs(tmp_path / "site")) == 2

    data = result_of(capsys, tmp_path)

    assert data["cause"] == "moved"
    assert (data["is_same_item"], data["has_same_value"]) == (True, True)
    assert data["good"]["run"] == good_run.id
    assert data["good"]["place"]["path"][-1] == "p.price"
    assert data["bad"]["place"]["path"][-1] == "p.cost"
    lines = [(line["sign"], line["text"].strip()) for line in data["structure"]]
    changed = [line for line in lines if line[0] != " "]
    assert changed == [("-", "p.price"), ("+", "p.cost")]

    assert execute(tmp_path, "diff", "site") == 1
    text = capsys.readouterr().out
    assert "Likely cause: the selector." in text
    assert "+   p.cost   <- here" in text
    assert """Suggestion: response.css(".cost::text").get()""" in text
    assert "It finds a value in all 3 saved pages that were tried without it." in text
    assert "In 3 it matches that of an earlier run." in text
    assert "Try your code on it: scrapy blackbox replay site --run" in text


@pytest.mark.parametrize(
    ("html", "cause"),
    [(SCRIPT, "in_code"), (SOLD_OUT, "gone"), (BLOCKED, "other_page"), (GOOD, None)],
)
def test_the_likely_cause(
    crawl: Crawl, tmp_path: Path, capsys: Any, html: str, cause: str | None
) -> None:
    record(crawl, tmp_path, GOOD)
    record(crawl, tmp_path, html)

    if cause is None:
        assert execute(tmp_path, "diff", "site", "--field", "price") == 2
        assert 'has an empty "price"' in capsys.readouterr().out
    else:
        assert result_of(capsys, tmp_path, "--field", "price")["cause"] == cause


def test_a_check_for_robots(crawl: Crawl, tmp_path: Path, capsys: Any) -> None:
    record(crawl, tmp_path, GOOD, {"Server": "nginx", "Date": "Monday"})
    headers = {"Server": "awselb", "Date": "Friday", "X-Amzn-Waf-Action": "challenge"}
    record(crawl, tmp_path, BLOCKED, headers)

    data = result_of(capsys, tmp_path, "--field", "price")

    assert data["cause"] == "robot_check"
    assert data["suggestion"] is None
    assert data["headers"] == {
        "server": {"bad": "awselb", "good": "nginx"},
        "x-amzn-waf-action": {"bad": "challenge", "good": ""},
    }

    assert execute(tmp_path, "diff", "site", "--field", "price") == 1
    text = capsys.readouterr().out
    assert 'Its header "x-amzn-waf-action: challenge" says so.' in text
    rows = [line.split() for line in text.splitlines()]
    assert ["server", "awselb", "nginx"] in rows
    assert ["x-amzn-waf-action", "challenge", "-"] in rows


def test_a_damaged_earlier_recording_does_not_stop_it(
    crawl: Crawl, tmp_path: Path, capsys: Any
) -> None:
    for html in (GOOD, GOOD, RENAMED):
        record(crawl, tmp_path, html)
    damaged = sorted((tmp_path / "site").glob("*.db"))[1]
    with sqlite3.connect(damaged) as connection:
        connection.execute("UPDATE bodies SET data = x'00'")

    data = result_of(capsys, tmp_path, "--field", "price")

    assert data["suggestion"]["code"] == 'response.css(".cost::text").get()'


def test_the_user_names_the_page(crawl: Crawl, tmp_path: Path, capsys: Any) -> None:
    record(crawl, tmp_path, GOOD)
    record(crawl, tmp_path, RENAMED)
    url = "http://shop.example/p/1"

    data = result_of(capsys, tmp_path, url, "--field", "price")

    assert (data["bad"]["url"], data["good"]["url"]) == (url, url)
    assert data["good"]["value"] == "£11.50"


def test_another_page_of_the_same_callback(
    crawl: Crawl, tmp_path: Path, capsys: Any
) -> None:
    class MixedSpider(ProductSpider):
        n_pages = 2

    def serve(request: Request) -> Response:
        html = GOOD if request.url.endswith("0") else RENAMED
        body = html.format(name="Relay", price=len(request.url))
        return HtmlResponse(request.url, body=body, encoding="utf-8", request=request)

    crawl(MixedSpider, recorder_settings(tmp_path) | offline(serve))

    data = result_of(capsys, tmp_path, "--field", "price")

    assert (data["is_same_item"], data["cause"]) == (False, "moved")
    assert not data["has_same_value"]


def test_a_list_that_needs_javascript_now(
    crawl: Crawl, tmp_path: Path, capsys: Any
) -> None:
    class ListSpider(ProductSpider):
        n_pages = 1

        def parse(self, response: Response) -> Iterator[Any]:
            # Without any product it still yields one, with nothing in it.
            for product in response.css("li") or [response.css("li")]:
                yield {
                    "name": product.css("b::text").get(),
                    "price": product.css("i::text").get(),
                }

    items = "".join(f"<li><b>Relay {n}</b><i>£{n}.50</i></li>" for n in range(10, 13))
    script = "<script>prices = ['£10.50', '£11.50']</script>"
    for number, body in enumerate((f"<ul>{items}</ul>", f"<ul></ul>{script}")):
        settings = offline(
            lambda request, body=body: HtmlResponse(  # type: ignore[misc]
                request.url, body=body, encoding="utf-8", request=request
            )
        )
        crawl(ListSpider, recorder_settings(tmp_path) | settings)
        for path in tmp_path.glob("site/2*.db"):
            path.rename(path.with_name(f"1000000{number}-000000-aaaaaa.db"))

    data = result_of(capsys, tmp_path, "--field", "price")

    assert (data["is_same_item"], data["cause"]) == (True, "in_code")


def test_without_a_good_page(crawl: Crawl, tmp_path: Path, capsys: Any) -> None:
    record(crawl, tmp_path, RENAMED, BLACKBOX_REQUIRED_FIELDS={"*": ["price"]})

    assert execute(tmp_path, "diff", "site") == 2
    assert "nothing to compare with" in capsys.readouterr().out


# Slow


class SleepingPipeline:
    def process_item(self, item: Any) -> Any:
        time.sleep(0.1)
        return item


class AsyncPipeline:
    async def process_item(self, item: Any) -> Any:
        await asyncio.sleep(0.1)
        return item


class PagesSpider(SiteSpider):
    path = "/product"
    seconds = 0.0

    async def start(self) -> AsyncIterator[Any]:
        for number in range(8):
            yield Request(self.site.url(f"{self.path}?{number}"))

    def parse(self, response: Response) -> Iterator[Any]:
        time.sleep(self.seconds)
        yield {"price": 1}


class SlowServerSpider(PagesSpider):
    path = "/slow"


class SlowBodySpider(PagesSpider):
    path = "/body-slow"


class ManyItemsSpider(PagesSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        for number in range(5):
            yield {"price": number}


class SlowCallbackSpider(PagesSpider):
    seconds = 0.1


@pytest.mark.parametrize(
    ("spider", "settings", "bottleneck"),
    [
        (SlowServerSpider, {}, "server"),
        (SlowServerSpider, {"ITEM_PIPELINES": {AsyncPipeline: 1}}, "server"),
        (SlowCallbackSpider, {}, "callback"),
        (PagesSpider, {"ITEM_PIPELINES": {SleepingPipeline: 1}}, "pipelines"),
        (ManyItemsSpider, {"ITEM_PIPELINES": {SleepingPipeline: 1}}, "pipelines"),
        (PagesSpider, {"DOWNLOAD_DELAY": 0.15}, "turn"),
        # The headers come at once, but the body takes long.
        (SlowBodySpider, {}, "server"),
    ],
)
def test_the_bottleneck(
    crawl: Crawl,
    tmp_path: Path,
    capsys: Any,
    spider: Any,
    settings: dict[str, Any],
    bottleneck: str,
) -> None:
    crawl(spider, recorder_settings(tmp_path) | settings)

    assert execute(tmp_path, "slow", "site", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    # Not ``bottleneck``, because these crawls are so short that a busy computer can
    # need more time to start and end them.
    explained = data["explained"]
    assert max(explained, key=explained.__getitem__) == bottleneck, explained

    assert execute(tmp_path, "slow", "site") == 0
    assert "Likely bottleneck: " in capsys.readouterr().out


def test_the_limit_of_the_project_is_named(
    crawl: Crawl, tmp_path: Path, capsys: Any
) -> None:
    settings = recorder_settings(tmp_path) | {"CONCURRENT_REQUESTS": 1}
    crawl(SlowBodySpider, settings)

    execute(tmp_path, "slow", "site")

    text = capsys.readouterr().out
    assert "More requests were waiting" in text
    assert "CONCURRENT_REQUESTS=1" in text


def test_no_bottleneck_from_a_part_of_the_requests(
    crawl: Crawl, tmp_path: Path, capsys: Any
) -> None:
    settings = {"BLACKBOX_RECORD": "failures", "BLACKBOX_FIRST_N": 1}
    crawl(PagesSpider, recorder_settings(tmp_path) | settings)

    execute(tmp_path, "slow", "site")
    assert "The bottleneck is unknown" in capsys.readouterr().out
    execute(tmp_path, "slow", "site", "--json")
    data = json.loads(capsys.readouterr().out)
    assert (data["is_partial"], data["bottleneck"], data["idle"]) == (True, None, None)


def test_a_crawl_without_times(crawl: Crawl, tmp_path: Path, capsys: Any) -> None:
    settings = recorder_settings(tmp_path) | {"BLACKBOX_RECORD": "none"}
    crawl(ProductSpider, settings | offline())

    assert execute(tmp_path, "slow", "site") == 2
    assert "has no times" in capsys.readouterr().out
