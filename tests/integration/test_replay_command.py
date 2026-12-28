"""``scrapy blackbox replay``"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from parsel import Selector
from scrapy import Spider
from scrapy.http import Response

from scrapy_blackbox.replay.compare import Outcome
from tests.commands import execute
from tests.conftest import Crawl
from tests.crawling import CrawlThread, SiteSpider
from tests.integration import parsing
from tests.integration.conftest import Record, Replay, recorder_settings
from tests.server import Site

Command = Callable[..., int]

REQUIRED = {"BLACKBOX_REQUIRED_FIELDS": {"dict": ["price"]}}


class OneSpiderLoader:
    """Stands for a project, whose code can change between two commands."""

    spider: type[Spider] | Exception

    @classmethod
    def from_settings(cls, settings: Any) -> OneSpiderLoader:
        return cls()

    def load(self, name: str) -> type[Spider]:
        if isinstance(self.spider, Exception):
            raise self.spider
        if name != self.spider.name:
            raise KeyError(name)
        return self.spider

    def find_by_request(self, request: Any) -> list[str]:
        return []

    def list(self) -> Any:
        return []


@pytest.fixture
def catalog(crawl: Crawl, tmp_path: Path) -> Path:
    crawl(parsing.CatalogSpider, recorder_settings(tmp_path) | REQUIRED)
    return tmp_path


@pytest.fixture
def replay(
    catalog: Path, crawl_thread: CrawlThread, site: Site, monkeypatch: Any
) -> Command:
    """Replay the catalog with the code of the given spider."""
    monkeypatch.setattr(
        "scrapy_blackbox.commands.replay.run_in_event_loop",
        lambda start: crawl_thread.run(start()),
    )

    def run(spider: Any, *options: str, **settings: Any) -> int:
        if isinstance(spider, type):
            spider = type(spider.__name__, (spider,), {"site": site})
        OneSpiderLoader.spider = spider
        site.hits.clear()
        exit_code = execute(
            catalog,
            "replay",
            "site",
            *options,
            SPIDER_LOADER_CLASS=OneSpiderLoader,
            **settings,
        )
        assert not site.hits
        return exit_code

    return run


def outcomes(capsys: Any) -> dict[str, str]:
    pages = json.loads(capsys.readouterr().out)["pages"]
    return {page["url"].rpartition("/")[2]: page["outcome"] for page in pages}


# Selectors


@pytest.mark.parametrize(
    ("spider", "code"),
    [
        (parsing.HelperSpider, parsing.read_price),
        (parsing.AsyncSpider, parsing.AsyncSpider),
        (parsing.LoaderSpider, parsing.LoaderSpider),
    ],
)
def test_the_line_of_a_broken_selector_is_found(
    record: Record, replay_offline: Any, spider: type[SiteSpider], code: Any
) -> None:
    from scrapy_blackbox.replay import ReplayReport

    results = replay_offline(spider, record(parsing.WorkingSpider))
    (selector,) = ReplayReport(results).empty_selectors()
    lines, first = inspect.getsourcelines(code)
    (broken_line,) = (n for n, line in enumerate(lines, first) if "BROKEN" in line)

    assert results[0].outcome is Outcome.BROKEN
    assert (selector.place.file, selector.place.line) == (parsing.__file__, broken_line)
    assert selector.is_suspicious


def test_parsel_is_the_same_after_a_replay(
    record: Record, replay_offline: Replay
) -> None:
    before = (Selector.css, Selector.xpath)

    replay_offline(parsing.HelperSpider, record(parsing.HelperSpider))

    assert (Selector.css, Selector.xpath) == before


# The command


def test_an_unchanged_spider_still_has_its_failure(
    replay: Command, capsys: Any
) -> None:
    exit_code = replay(parsing.CatalogSpider)
    output = capsys.readouterr().out

    assert exit_code == 1
    assert "Replayed 6 pages of site" in output
    assert 'Note: 1 of the "same" pages still fails as before.' in output
    problem, optional = output.split("Also empty, which can be normal:")
    assert ".gone::text" in problem.partition("Selectors that matched nothing")[2]
    assert "1 of 1 page of parse_product" in problem
    assert ".note::text" not in problem
    assert "3 of 3 pages of parse_product" in optional


def test_a_repaired_spider(replay: Command, capsys: Any) -> None:
    exit_code = replay(parsing.RepairedCatalogSpider)
    output = capsys.readouterr().out

    assert exit_code == 0
    assert 'fixed: 1 page, parse_product: "price" has a value now' in output
    assert "price: (empty) -> 9.50" in output


def test_a_link_that_is_not_followed_any_more(replay: Command, capsys: Any) -> None:
    exit_code = replay(parsing.LostLinkSpider)
    output = capsys.readouterr().out

    assert exit_code == 1
    assert "broken: 2 pages, parse_product: 1 request before, 0 now" in output
    assert "no longer follows GET http://127.0.0.1" in output
    assert "/next/1 for parse_next" in output


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (["--failed"], {"3"}),
        (["--limit", "1"], {"3"}),
        (["--callback", "parse_product"], {"1", "2", "3"}),
        (["--tag", "tag-2"], {"2"}),
        (["--callback", "parse_product", "--tag", "tag-1"], {"1"}),
    ],
)
def test_pages_can_be_chosen(
    replay: Command, capsys: Any, options: list[str], expected: set[str]
) -> None:
    replay(parsing.CatalogSpider, "--json", *options)

    assert {name for name in outcomes(capsys) if name in "123"} == expected


def test_one_page_can_be_chosen_by_url_or_request(
    replay: Command, capsys: Any, site: Site
) -> None:
    replay(parsing.CatalogSpider, "--json", "--url", site.url("/p/2"))
    (page,) = json.loads(capsys.readouterr().out)["pages"]
    replay(parsing.CatalogSpider, "--json", "--request", page["request"])

    assert page["url"] == site.url("/p/2")
    assert outcomes(capsys) == {"2": "same"}


def test_one_field_can_be_chosen(replay: Command, capsys: Any) -> None:
    exit_code = replay(parsing.LostLinkSpider, "--field", "number")

    # The page without a price failed in the crawl, and that did not change.
    assert exit_code == 1
    assert "broken" not in capsys.readouterr().out


def test_json_has_everything(replay: Command, capsys: Any) -> None:
    replay(parsing.LostLinkSpider, "--json")
    data = json.loads(capsys.readouterr().out)

    assert data["counts"]["broken"] == 3
    assert data["pages"][0]["lost_requests"][0].endswith("/next/1 for parse_next")
    assert data["blocked_connections"] == []


class MarkingMiddleware:
    def process_spider_input(self, response: Response) -> None:
        response.meta["mark"] = True


class MarkedSpider(parsing.CatalogSpider):
    def parse_product(self, response: Response, number: int) -> Any:
        yield {"number": number, "price": response.meta.get("mark")}


@pytest.mark.parametrize(
    ("options", "has_mark"), [([], True), (["--no-spider-middlewares"], False)]
)
def test_spider_middlewares_can_be_left_out(
    replay: Command, capsys: Any, options: list[str], has_mark: bool
) -> None:
    settings = {"SPIDER_MIDDLEWARES": {MarkingMiddleware: 1}}
    replay(MarkedSpider, "--json", "--tag", "tag-1", *options, **settings)
    (page,) = json.loads(capsys.readouterr().out)["pages"]

    ((pair),) = page["different_items"]
    assert (pair["after"]["price"] is True) == has_mark


def test_selectors_can_be_left_out(replay: Command, capsys: Any) -> None:
    replay(parsing.CatalogSpider, "--no-selectors")

    assert "matched nothing" not in capsys.readouterr().out


class NeedsArgument(parsing.RepairedCatalogSpider):
    def __init__(self, category: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)


@pytest.mark.parametrize(
    ("spider", "options", "message"),
    [
        (SyntaxError("bad code"), [], "cannot be loaded. SyntaxError: bad code"),
        (NeedsArgument, [], "could not start: TypeError"),
        (parsing.CatalogSpider, ["--callback", "nothing"], "fits these options"),
        (parsing.CatalogSpider, ["--url", "http://a.example/"], "Never seen in run"),
        (parsing.CatalogSpider, ["--request", "5"], "No request 5"),
    ],
)
def test_a_replay_that_cannot_start(
    replay: Command, capsys: Any, spider: Any, options: list[str], message: str
) -> None:
    exit_code = replay(spider, *options)

    assert exit_code == 2
    assert message in capsys.readouterr().out


def test_an_argument_can_be_given(replay: Command) -> None:
    assert replay(NeedsArgument, "-a", "category=relays") == 0


@pytest.mark.parametrize("options", [["--limit", "0"], ["-a", "category"]])
def test_an_option_in_the_wrong_form(replay: Command, options: list[str]) -> None:
    with pytest.raises(SystemExit):
        replay(parsing.CatalogSpider, *options)


def test_why_shows_how_to_replay(catalog: Path, capsys: Any, site: Site) -> None:
    execute(catalog, "why", "site", site.url("/p/3"))

    last_line = capsys.readouterr().out.splitlines()[-1]
    url = site.url("/p/3")
    assert last_line == f"Replay: scrapy blackbox replay site --url {url}"


SETTINGS = """
SPIDER_MODULES = ["shop"]
COMMANDS_MODULE = "scrapy_blackbox.commands"
TWISTED_REACTOR_ENABLED = {has_reactor}
"""

SPIDER = """
from scrapy import Request, Spider

class Shop(Spider):
    name = "site"

    def parse_product(self, response, number):
        yield {"number": number, "price": response.css(".price::text").get()}
        yield Request(response.urljoin(f"/next/{number}"), self.parse_next)

    def parse_next(self, response):
        yield {"price": "1.00"}
"""


@pytest.mark.parametrize("has_reactor", [True, False])
def test_the_command_in_a_real_project(
    catalog: Path, tmp_path: Path, has_reactor: bool
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "scrapy.cfg").write_text("[settings]\ndefault = shop_settings\n")
    (project / "shop_settings.py").write_text(SETTINGS.format(has_reactor=has_reactor))
    (project / "shop.py").write_text(SPIDER)
    source = Path(__file__).parents[2] / "src"
    options = ["--dir", str(catalog)]

    process = subprocess.run(
        [sys.executable, "-m", "scrapy", "blackbox", "replay", "site", *options],
        cwd=project,
        env={"PYTHONPATH": str(source), "PATH": ""},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert "fixed: 1 page" in process.stdout, process.stderr
    assert process.returncode == 0
