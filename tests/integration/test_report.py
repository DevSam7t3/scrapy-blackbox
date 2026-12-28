"""``scrapy blackbox report``, reports at the end of a crawl, and replay reports."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import time
import zlib
from base64 import b64decode
from collections.abc import AsyncIterator, Callable, Iterator
from html import unescape
from pathlib import Path
from typing import Any, ClassVar

import pytest
from scrapy import Request
from scrapy.exceptions import CloseSpider
from scrapy.http import HtmlResponse, Response
from scrapy.http.request import NO_CALLBACK

from scrapy_blackbox.report import ReportOptions, write_report
from scrapy_blackbox.report.collect import RESERVED_BYTES, collect
from scrapy_blackbox.report.encode import for_browser, json_in_html, pack_body
from scrapy_blackbox.store.reader import PageChoice, open_recording
from scrapy_blackbox.store.runs import delete_run, read_run
from tests.commands import execute
from tests.conftest import Crawl
from tests.crawling import SiteSpider, offline
from tests.integration.conftest import recorder_settings, recordings
from tests.integration.test_replay_command import (  # noqa: F401
    HidingSpider,
    catalog,
    replay,
)
from tests.server import Site

SETTINGS = {
    "BLACKBOX_REQUIRED_FIELDS": {"*": ["price"]},
    "RETRY_TIMES": 1,
}


class ShopSpider(SiteSpider):
    """A list, a good and a bad product, an error, and a failed download."""

    options: ClassVar[dict[str, Any]] = {}

    async def start(self) -> AsyncIterator[Any]:
        yield Request(self.site.url("/list"), self.parse_list)

    def parse_list(self, response: Response) -> Iterator[Any]:
        for name in ("good", "bad", "crash"):
            meta = {"blackbox": self.options[name]} if name in self.options else {}
            yield Request(self.site.url(f"/p/{name}"), self.parse_product, meta=meta)
        yield Request("http://127.0.0.1:1/closed", self.parse_product)
        yield Request(self.site.url("/list"), self.parse_list)

    def parse_product(self, response: Response) -> Iterator[Any]:
        if response.url.endswith("crash"):
            raise ValueError("unexpected page")
        yield {"price": None if response.url.endswith("bad") else 5, "name": "Relay"}


def record(crawl: Crawl, folder: Path, spider: Any = ShopSpider, **more: Any) -> Path:
    crawl(spider, recorder_settings(folder) | SETTINGS | more)
    (path,) = recordings(folder)
    return path


def data_of(path: Path, **options: Any) -> dict[str, Any]:
    return collect(read_run(path), ReportOptions(**options)).data


def by_name(data: dict[str, Any]) -> dict[str, Any]:
    """The first request for each page. The list is requested twice."""
    entries = reversed(data["requests"])
    return {entry["url"].rpartition("/")[2]: entry for entry in entries}


# What it holds


def test_the_overview_counts_and_groups_the_problems(
    crawl: Crawl, tmp_path: Path
) -> None:
    data = data_of(record(crawl, tmp_path))

    assert data["counts"] == {
        "pages": 5,
        "failed": 3,
        "open": 0,
        "items": 2,
        "skipped": 1,
    }
    assert {(p["title"], p["callback"], p["count"]) for p in data["problems"]} == {
        ('"price" is empty', "parse_product", 1),
        ("ValueError in parse_product", "parse_product", 1),
        ("The download failed: DownloadConnectionRefusedError", "parse_product", 1),
    }


def test_a_page_knows_its_way_items_and_attempts(crawl: Crawl, tmp_path: Path) -> None:
    pages = by_name(data_of(record(crawl, tmp_path)))
    bad, closed = pages["bad"], pages["closed"]

    assert (bad["tone"], bad["parent"]) == ("bad", pages["list"]["id"])
    assert bad["items"][0]["missing"] == ["price"]
    assert "blackbox replay site" in bad["command"]
    # The attempts belong to the page, and are no pages of their own.
    assert [attempt["kind"] for attempt in closed["attempts"]] == ["callback", "retry"]
    assert closed["parent"] == pages["list"]["id"]
    assert "unexpected page" in pages["crash"]["errors"][0]["traceback"]


def test_a_choice_brings_the_way_to_it(crawl: Crawl, tmp_path: Path) -> None:
    path = record(crawl, tmp_path)

    pages = by_name(data_of(path, choice=PageChoice(only_failed=True)))

    assert pages.keys() == {"list", "bad", "crash", "closed"}


def test_the_limit_drops_bodies_first_and_then_good_requests(
    crawl: Crawl, tmp_path: Path
) -> None:
    path = record(crawl, tmp_path)
    everything = data_of(path)
    others: dict[str, Any] = {"requests": [], "problems": [], "left_out": {}}
    size = len(json_in_html(everything["requests"]))
    reserved = RESERVED_BYTES + len(json_in_html(everything | others))

    small = data_of(path, max_bytes=reserved + size)
    smaller = data_of(path, max_bytes=reserved + size * 3 // 4)

    assert everything["left_out"] == {"requests": 0, "bodies": 0, "hidden": 0}
    assert (small["left_out"]["requests"], small["left_out"]["bodies"]) == (0, 4)
    assert smaller["left_out"]["requests"] > 0
    # All failures, and the way to them.
    assert {"list", "bad", "crash", "closed"} <= by_name(smaller).keys()


def test_a_report_respects_its_limit(crawl: Crawl, tmp_path: Path) -> None:
    def serve(request: Request) -> Response:
        # Such a page does not get smaller when it is compressed.
        body = b"<html>" + os.urandom(300_000)
        return HtmlResponse(request.url, body=body, encoding="latin-1", request=request)

    class LargePages(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(12):
                yield Request(f"http://shop.example/{number}")

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"price": 1}

    path = record(crawl, tmp_path, LargePages, **offline(serve))
    limit = 1024 * 1024
    write_report(read_run(path), tmp_path / "r.html", ReportOptions(max_bytes=limit))

    size = (tmp_path / "r.html").stat().st_size
    assert limit // 2 < size <= limit


def test_the_project_can_ask_for_a_page_or_hide_it(
    crawl: Crawl, tmp_path: Path
) -> None:
    class ChoosingSpider(ShopSpider):
        options: ClassVar[dict[str, Any]] = {
            "good": {"report": True},
            "bad": {"report": False},
        }

    rules = [{"callback": "parse_list", "report": False}]
    path = record(crawl, tmp_path, ChoosingSpider, BLACKBOX_RULES=rules)
    data = data_of(path, max_bytes=RESERVED_BYTES + 4500)
    text = json.dumps(data["requests"])

    # The list is only a place on the way, and says nothing about itself.
    assert "/p/good" in text
    assert "/p/bad" not in text
    assert "/list" not in text
    hidden = [entry for entry in data["requests"] if entry.get("is_hidden")]
    assert len(hidden) == 1
    assert data["left_out"]["hidden"] == 3


def test_a_recording_without_the_newest_column(crawl: Crawl, tmp_path: Path) -> None:
    import sqlite3

    path = record(crawl, tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE requests DROP COLUMN report")

    assert data_of(path)["counts"]["pages"] == 5


class ChainSpider(SiteSpider):
    """Each page leads to the next one."""

    length = 800

    async def start(self) -> AsyncIterator[Any]:
        yield Request("http://shop.example/0", cb_kwargs={"number": 0})

    def parse(self, response: Response, number: int) -> Iterator[Any]:
        yield {"price": number}
        if number < self.length:
            next_number = {"number": number + 1}
            url = f"http://shop.example/{number + 1}"
            yield Request(url, cb_kwargs=next_number)


def empty_page(request: Request) -> Response:
    return HtmlResponse(request.url, body=b"<p>", encoding="utf-8", request=request)


def test_a_long_chain_does_not_take_long(crawl: Crawl, tmp_path: Path) -> None:
    path = record(crawl, tmp_path, ChainSpider, **offline(empty_page), DEPTH_LIMIT=0)

    start = time.perf_counter()
    data = data_of(path)

    assert data["counts"]["pages"] == ChainSpider.length + 1
    # Looking up the whole way for each page took longer than this.
    assert time.perf_counter() - start < 2.5


def test_pages_that_were_never_downloaded_did_not_work(
    crawl: Crawl, tmp_path: Path
) -> None:
    class StoppedSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(6):
                yield Request(f"http://shop.example/{number}")

        def parse(self, response: Response) -> Iterator[Any]:
            yield {"price": 1}
            raise CloseSpider("enough")

    settings = offline(empty_page) | {"CONCURRENT_REQUESTS": 1}
    counts = data_of(record(crawl, tmp_path, StoppedSpider, **settings))["counts"]

    assert counts["pages"] == 6
    assert counts["open"] > 0
    assert counts["failed"] == 0


def test_an_awaited_download_is_no_page(crawl: Crawl, tmp_path: Path) -> None:
    class AwaitingSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            assert self.crawler.engine is not None
            request = Request("http://127.0.0.1:1/closed", callback=NO_CALLBACK)
            try:
                await self.crawler.engine.download_async(request)
            except Exception:
                yield {"price": 1}

    path = record(crawl, tmp_path, AwaitingSpider, BLACKBOX_REPORT="failures")
    data = data_of(path)

    assert (data["counts"]["pages"], data["counts"]["failed"]) == (1, 0)
    assert data["problems"] == []
    assert not path.with_suffix(".html").exists()


def test_the_problems_match_the_chosen_pages(crawl: Crawl, tmp_path: Path) -> None:
    path = record(crawl, tmp_path)

    for choice in (
        PageChoice(only_failed=True),
        PageChoice(only_failed=True, limit=1),
        PageChoice(callback="parse_list"),
    ):
        data = data_of(path, choice=choice)
        n_problems = sum(problem["count"] for problem in data["problems"])
        assert n_problems == data["counts"]["failed"]
        assert choice.limit is None or data["counts"]["pages"] == choice.limit


def test_a_hidden_page_is_not_in_a_replay_either(crawl: Crawl, tmp_path: Path) -> None:
    class HidingOneSpider(ShopSpider):
        options: ClassVar[dict[str, Any]] = {"bad": {"report": False}}

    path = record(crawl, tmp_path, HidingOneSpider)
    with open_recording(path) as connection:
        rows = connection.execute("SELECT id, url FROM requests").fetchall()
    ids = {row["url"].rpartition("/")[2]: row["id"] for row in rows}
    hidden_url = next(row["url"] for row in rows if row["url"].endswith("/p/bad"))
    page = {
        "outcome": "broken",
        "callback": "parse_product",
        "difference": "",
        "different_items": [],
        "lost_requests": [f"GET {hidden_url}"],
        "new_requests": [],
    }
    replay_data = {
        "counts": {"broken": 2, "same": 0},
        "pages": [
            page | {"request": ids["bad"], "url": hidden_url},
            page | {"request": ids["list"], "url": "http://shop.example/list"},
        ],
    }

    data = data_of(path, replay=replay_data)

    assert "/p/bad" not in json.dumps(data)
    assert data["replay"]["counts"]["broken"] == 1


def test_markup_and_replays_count_for_the_limit(crawl: Crawl, tmp_path: Path) -> None:
    class MarkupSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            for _ in range(30):
                # Each of these takes six characters in the file.
                yield {"price": 1, "html": "<&>" * 10_000}

    path = record(crawl, tmp_path, MarkupSpider)
    values = {"before": {"html": "<" * 50_000}, "after": None}
    pages = [
        {
            "request": str(number),
            "outcome": "broken",
            "different_items": [values],
            "lost_requests": [],
            "new_requests": [],
        }
        for number in range(30)
    ]
    limit = 1024 * 1024
    options = ReportOptions(
        max_bytes=limit, replay={"counts": {"broken": 30}, "pages": pages}
    )
    write_report(read_run(path), tmp_path / "r.html", options)

    assert (tmp_path / "r.html").stat().st_size <= limit


@pytest.mark.parametrize(
    "encoding", ["cp932", "euc_jp", "cp949", "big5hkscs", "utf-16-le", "cp1252"]
)
def test_a_body_is_readable_in_every_browser(encoding: str) -> None:
    text = "caf\xe9" if encoding == "cp1252" else "\u65e5\u672c"

    packed = pack_body(zlib.compress(text.encode(encoding)), encoding)

    assert zlib.decompress(b64decode(packed)).decode() == text


def test_values_that_a_browser_would_change() -> None:
    values = {"id": 12345678901234567891, "n": 5, "b": True, "t": "a\u202eb"}
    shown = for_browser(values)

    assert shown == {"id": "12345678901234567891", "n": 5, "b": True, "t": "a\ufffdb"}


# The command, and the end of a crawl


def test_the_command_writes_a_private_file(
    crawl: Crawl, tmp_path: Path, capsys: Any
) -> None:
    path = record(crawl, tmp_path)
    for _ in range(2):
        assert execute(tmp_path, "report", "site") == 0
    target = path.with_suffix(".html")
    size = target.stat().st_size
    execute(tmp_path, "report", "site", "--no-bodies")

    assert f"Report: {target}" in capsys.readouterr().out
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.stat().st_size < size
    assert "{{" not in target.read_text(encoding="utf-8").partition("<script")[0]


def test_a_file_that_was_named_is_never_replaced(
    crawl: Crawl, tmp_path: Path, capsys: Any
) -> None:
    record(crawl, tmp_path)
    notes = tmp_path / "notes.html"
    notes.write_text("mine")

    assert execute(tmp_path, "report", "site", "-o", str(notes)) == 2
    assert notes.read_text() == "mine"
    assert "exists already" in capsys.readouterr().out


class GoodSpider(SiteSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        yield {"price": 1}


@pytest.mark.parametrize(
    ("spider", "mode", "has_report"),
    [
        (ShopSpider, "off", False),
        (ShopSpider, "failures", True),
        (ShopSpider, "always", True),
        (GoodSpider, "failures", False),
        (GoodSpider, "always", True),
    ],
)
def test_a_crawl_can_end_with_a_report(
    crawl: Crawl, tmp_path: Path, spider: Any, mode: str, has_report: bool
) -> None:
    path = record(crawl, tmp_path, spider, BLACKBOX_REPORT=mode)

    assert path.with_suffix(".html").exists() == has_report


def test_a_failed_report_changes_nothing(
    crawl: Crawl, tmp_path: Path, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(*args: Any) -> None:
        raise RuntimeError("no report")

    monkeypatch.setattr("scrapy_blackbox.recorder.write_report", fail)
    settings = recorder_settings(tmp_path) | {"BLACKBOX_REPORT": "always"}
    result = crawl(GoodSpider, settings)
    (path,) = recordings(tmp_path)

    assert result.stats["finish_reason"] == "finished"
    assert result.stats["blackbox/reports_failed"] == 1
    assert "The recording is not affected" in caplog.text
    assert data_of(path)["counts"]["items"] == 1


def test_the_reports_go_with_the_recording(crawl: Crawl, tmp_path: Path) -> None:
    path = record(crawl, tmp_path, BLACKBOX_REPORT="always")
    path.with_name(f"{path.stem}-replay.html").touch()

    delete_run(read_run(path))

    assert list(path.parent.iterdir()) == []


# In a real browser

CHROME = next(
    filter(
        None,
        [
            shutil.which("google-chrome"),
            shutil.which("chromium"),
            *(
                path
                for path in (
                    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                )
                if os.path.exists(path)
            ),
        ],
    ),
    None,
)
needs_browser = pytest.mark.skipif(CHROME is None, reason="Chrome is not installed")


def shown(report: Path, address: str, profile: Path) -> str:
    """The page as the browser has it after the report's own program ran."""
    assert CHROME is not None
    process = subprocess.run(
        [
            CHROME,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--no-first-run",
            f"--user-data-dir={profile}",
            "--virtual-time-budget=4000",
            "--dump-dom",
            f"{report.as_uri()}{address}",
        ],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        check=False,
    )
    main = re.search(r"<main.*</main>", process.stdout, re.DOTALL)
    assert main is not None, process.stderr
    return main[0]


def text_of(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", html)).split())


@needs_browser
def test_every_view_in_a_browser(crawl: Crawl, tmp_path: Path) -> None:
    path = record(crawl, tmp_path / "recordings", BLACKBOX_REPORT="always")
    report = path.with_suffix(".html")
    bad = by_name(data_of(path))["bad"]["id"]

    def view(address: str) -> str:
        return text_of(shown(report, address, tmp_path / "profile"))

    overview = view("#/")
    assert overview.index("3 of 5 pages need attention") < overview.index(
        "What went wrong"
    )
    assert overview.index("What went wrong") < overview.index("The crawl in numbers")
    assert "/p/bad" in view("#/requests?show=bad")
    assert "Missing: price" in view("#/items?show=bad")
    assert "No replay yet" in view("#/replay")

    details = view(f"#/request/{bad}?show=page")
    places = ['"price" is empty', "The item", "How the spider got here", "Saved page"]
    assert sorted(places, key=details.index) == places
    assert "/list" in details


HOSTILE = """<html><head>
<title></title></script><script>document.title = 'ran'; parent.hacked = 1</script>
<link rel="stylesheet" href="{site}/css"><link rel="prerender" href="{site}/pre">
<meta http-equiv="refresh" content="0; url={site}/refresh"><base href="{site}/base/">
</head><body onload="fetch('{site}/onload')">
<img src="{site}/image" onerror="fetch('{site}/onerror')">
<iframe src="{site}/frame"></iframe><object data="{site}/object"></object>
<video src="{site}/video" autoplay></video><style>@import '{site}/import';
body {{ background: url({site}/background) }}</style>
<svg><script>fetch('{site}/svg')</script><image href="{site}/svgimage"/></svg>
<form action="{site}/form"><input autofocus onfocus="this.form.submit()"></form>
<b>still here</b></body></html>"""

INJECTION = "</script><script>window.hacked=1</script><img src=x onerror=hacked=1>"


@needs_browser
def test_a_hostile_page_can_do_nothing(
    crawl: Crawl, tmp_path: Path, site: Site
) -> None:
    address = f"http://127.0.0.1:{site.port}"

    def serve(request: Request) -> Response:
        return HtmlResponse(
            request.url,
            body=HOSTILE.format(site=address),
            encoding="utf-8",
            headers={"X-Text": INJECTION},
            request=request,
        )

    class HostileSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(f"http://shop.example/{INJECTION}")

        def parse(self, response: Response) -> Iterator[Any]:
            yield {INJECTION: INJECTION, "price": None}
            raise ValueError(INJECTION)

    path = record(crawl, tmp_path / "recordings", HostileSpider, **offline(serve))
    report = tmp_path / "report.html"
    write_report(read_run(path), report)
    (page,) = data_of(path)["requests"]
    site.hits.clear()

    for view in ("#/", "#/requests", "#/items", f"#/request/{page['id']}?show=page"):
        html = shown(report, view, tmp_path / "profile")
        # The text is shown, and no element was made from it.
        assert "<img" not in re.sub(r'srcdoc="[^"]*"', "", html)
        assert "<script" not in re.sub(r'srcdoc="[^"]*"', "", html)

    assert INJECTION in text_of(html) or "window.hacked=1" in unescape(html)
    assert 'sandbox=""' in html
    assert "still here" in html
    assert not site.hits


@needs_browser
def test_a_replay_report_shows_old_and_new_values(
    replay: Callable[..., int],  # noqa: F811
    catalog: Path,  # noqa: F811
    tmp_path: Path,
    capsys: Any,
) -> None:
    assert replay(HidingSpider, "--html") == 1
    (report,) = catalog.rglob("*-replay.html")
    text = text_of(shown(report, "#/replay", tmp_path / "profile"))

    assert f"Report: {report}" in capsys.readouterr().out
    assert "broken" in text
    assert ".pricex::text" in text
    assert "In the crawl 9.50" in text
    assert "Now empty" in text
