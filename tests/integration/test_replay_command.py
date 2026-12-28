"""``scrapy blackbox replay``"""

from __future__ import annotations

import inspect
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from parsel import Selector
from scrapy import Request, Spider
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
        if isinstance(cls.spider, Exception):
            raise cls.spider
        return cls()

    def load(self, name: str) -> Any:
        return self.spider

    def find_by_request(self, request: Any) -> list[str]:
        return []

    def list(self) -> Any:
        return ["site"]


@pytest.fixture
def catalog(crawl: Crawl, tmp_path: Path) -> Path:
    crawl(parsing.CatalogSpider, recorder_settings(tmp_path) | REQUIRED)
    return tmp_path


@pytest.fixture
def replay(
    catalog: Path, crawl_thread: CrawlThread, site: Site, monkeypatch: Any
) -> Command:
    """Replay the catalog with the code of the given spider."""
    # The reactor of the tests is already running, in another thread.
    monkeypatch.setattr(
        "scrapy_blackbox.commands.replay.prepare_event_loop", lambda settings: None
    )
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
    assert "Note: 1 page fails as in the crawl, or in another way." in output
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
    assert re.search(r"/next/\d for parse_next", output)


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


def test_a_limit_chooses_pages_of_every_callback(replay: Command, capsys: Any) -> None:
    replay(parsing.CatalogSpider, "--json", "--limit", "3")
    pages = json.loads(capsys.readouterr().out)["pages"]

    assert sorted(page["callback"] for page in pages) == [
        "parse_next",
        "parse_product",
        "parse_product",
    ]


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

    assert exit_code == 0
    assert "broken" not in capsys.readouterr().out


def test_json_has_everything(replay: Command, capsys: Any) -> None:
    replay(parsing.LostLinkSpider, "--json")
    data = json.loads(capsys.readouterr().out)

    assert data["counts"]["broken"] == 3
    lost = [text for page in data["pages"] for text in page["lost_requests"]]
    # Pages can arrive in any order.
    assert sorted(text.rpartition("/")[2] for text in lost) == [
        f"{number} for parse_next" for number in (1, 2, 3)
    ]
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
        (SyntaxError("bad code"), [], "SyntaxError: bad code"),
        (NeedsArgument, [], "could not start: TypeError"),
        (parsing.CatalogSpider, ["--callback", "nothing"], "fits these options"),
        (parsing.CatalogSpider, ["--url", "http://a.example/"], "Never seen in run"),
        (parsing.CatalogSpider, ["--request", "5"], "No request 5"),
        (parsing.CatalogSpider, ["--field", "prise"], 'They have "number", "price"'),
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


@pytest.mark.parametrize("options", [["--limit", "0"], ["-a", "x"], ["--url", ""]])
def test_an_option_in_the_wrong_form(replay: Command, options: list[str]) -> None:
    with pytest.raises(SystemExit):
        replay(parsing.CatalogSpider, *options)


def test_why_shows_how_to_replay(catalog: Path, capsys: Any, site: Site) -> None:
    execute(catalog, "why", "site", site.url("/p/3"))

    last_line = capsys.readouterr().out.splitlines()[-1]
    url = site.url("/p/3")
    assert last_line == f"Replay: scrapy blackbox replay site --url {url}"


# Selectors that are hard to judge


class RowsSpider(SiteSpider):
    """A list in which one row of six has its price in another element."""

    fallback = True

    def parse(self, response: Response) -> Any:
        rows = "".join(f"<p><b>{n}</b><i>{n}.00</i></p>" for n in range(5))
        page = Selector(f"{rows}<p><b>5</b><em>5.00</em></p>")
        for row in page.css("p"):
            price = row.css("i::text").get()
            if price is None and self.fallback:
                price = row.css("em::text").get()
            yield {"name": row.css("b::text").get(), "price": price}


class NoFallbackSpider(RowsSpider):
    fallback = False


class VariableSpider(SiteSpider):
    def parse(self, response: Response) -> Any:
        query = "//h1[@class=$selector]/text()"
        yield {"name": response.xpath(query, selector="name").get()}


def test_a_selector_that_fails_in_some_rows(
    record: Record, replay_offline: Any
) -> None:
    from scrapy_blackbox.replay import ReplayReport

    results = replay_offline(NoFallbackSpider, record(RowsSpider))
    (selector,) = ReplayReport(results).empty_selectors()

    assert results[0].comparison.emptied_fields == ["price"]
    assert selector.place.query == "i::text"
    assert (selector.n_empty, selector.n_partial) == (0, 1)
    assert selector.is_suspicious


def test_an_xpath_can_have_a_variable_with_any_name(
    record: Record, replay_offline: Replay
) -> None:
    (result,) = replay_offline(VariableSpider, record(VariableSpider))

    assert (result.outcome, result.items) == (Outcome.SAME, [{"name": "Relay"}])


class HidingSpider(parsing.RepairedCatalogSpider):
    """The same broken selector changes one page and breaks another one."""

    def parse_product(self, response: Response, number: int) -> Any:
        response.css(".note::text").get()
        default = "unknown" if number == 1 else None
        price = response.css(".pricex::text").get(default=default)
        yield {"number": number, "price": price}
        yield Request(self.site.url(f"/next/{number}"), self.parse_next)


def test_a_changed_page_does_not_excuse_a_selector(
    replay: Command, capsys: Any
) -> None:
    replay(HidingSpider, "--json")
    selectors = json.loads(capsys.readouterr().out)["empty_selectors"]

    assert ".pricex::text" in [s["selector"] for s in selectors if s["is_suspicious"]]


def test_an_optional_selector_is_not_blamed_for_something_else() -> None:
    from scrapy_blackbox.replay import PageResult, ReplayReport
    from scrapy_blackbox.replay.compare import Comparison
    from scrapy_blackbox.replay.selectors import Matches, Place
    from tests.recordings import PAGE

    place = Place("shop.py", 5, ".type::text")

    def page(outcome: Outcome, hits: int) -> PageResult:
        uses = {place: Matches(calls=1, hits=hits)}
        return PageResult(PAGE, Comparison(outcome), [], selectors=uses)

    # It is also empty on a quarter of the good pages.
    good = [page(Outcome.SAME, hits=min(number % 4, 1)) for number in range(40)]
    (selector,) = ReplayReport([*good, page(Outcome.BROKEN, 0)]).empty_selectors()

    assert (selector.n_empty, selector.is_suspicious) == (11, False)

    # A selector that failed on one good page can still be the cause.
    pages = [page(Outcome.SAME, hits=min(number, 1)) for number in range(15)]
    pages += [page(Outcome.BROKEN, hits=0)] * 5
    (selector,) = ReplayReport(pages).empty_selectors()
    assert selector.is_suspicious


# Programs


class PrintingSpider(parsing.RepairedCatalogSpider):
    def parse_product(self, response: Response, number: int) -> Any:
        print("hello from the spider")
        yield from super().parse_product(response, number)


def test_what_a_spider_prints_is_not_part_of_the_json(
    replay: Command, capsys: Any
) -> None:
    replay(PrintingSpider, "--json")
    captured = capsys.readouterr()

    assert json.loads(captured.out)["counts"]["fixed"] == 1
    assert "hello from the spider" in captured.err


SETTINGS = """
SPIDER_MODULES = ["shop"]
COMMANDS_MODULE = "scrapy_blackbox.commands"
ADDONS = {"scrapy_blackbox.Addon": 500}
LOG_LEVEL = "ERROR"
"""

SPIDER = """
import sys
from scrapy import Request, Spider

class Shop(Spider):
    name = "site"

    def __init__(self, category="none", **kwargs):
        super().__init__(**kwargs)
        self.category = category

    async def start(self):
        yield Request("data:text/html,<b>1</b>")

    def parse(self, response):
        yield {"category": self.category, "price": response.css("b::text").get()}

    def parse_product(self, response, number):
        yield {"number": number, "price": response.css(".price::text").get()}
        yield Request(response.urljoin(f"/next/{number}"), self.parse_next)

    def parse_next(self, response):
        yield {"price": "1.00"}
"""

Scrapy = Callable[..., subprocess.CompletedProcess[str]]


@pytest.fixture
def scrapy(tmp_path: Path) -> Scrapy:
    """Runs the scrapy command in a project of its own."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "scrapy.cfg").write_text("[settings]\ndefault = shop_settings\n")
    (project / "shop_settings.py").write_text(SETTINGS)
    (project / "shop.py").write_text(SPIDER)
    source = Path(__file__).parents[2] / "src"

    def run(*arguments: str, spider: str = SPIDER) -> Any:
        (project / "shop.py").write_text(spider)
        return subprocess.run(
            [sys.executable, "-m", "scrapy", *arguments],
            cwd=project,
            env={"PYTHONPATH": str(source), "PATH": "", "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    return run


@pytest.mark.parametrize(
    "setting",
    [
        "TWISTED_REACTOR_ENABLED=True",
        "TWISTED_REACTOR_ENABLED=False",
        "TWISTED_REACTOR=twisted.internet.selectreactor.SelectReactor",
    ],
)
def test_the_command_in_a_real_project(
    catalog: Path, scrapy: Scrapy, setting: str
) -> None:
    process = scrapy("blackbox", "replay", "site", "--dir", str(catalog), "-s", setting)

    assert "fixed: 1 page" in process.stdout, process.stderr
    assert process.returncode == 0


def test_the_arguments_of_a_real_crawl_are_used_again(scrapy: Scrapy) -> None:
    crawl = scrapy("crawl", "site", "-a", "category=relays", "-s", "BLACKBOX_ENABLED=1")
    process = scrapy("blackbox", "replay", "site", "--json")
    data = json.loads(process.stdout)

    assert crawl.returncode == 0, crawl.stderr
    assert (data["counts"]["same"], data["notes"]) == (1, []), process.stderr


@pytest.mark.parametrize(
    ("spider", "message"),
    [
        (SPIDER + "\ndef", "SyntaxError"),
        (SPIDER + "\nimport os; os.environ['SHOP_API_KEY']", "KeyError"),
        (SPIDER.replace('name = "site"', 'name = "other"'), "no spider named site"),
        (
            SPIDER.replace('yield {"number"', 'raise SystemExit(0); yield {"number"'),
            "SystemExit(0)",
        ),
    ],
)
def test_a_project_that_cannot_run(
    catalog: Path, scrapy: Scrapy, spider: str, message: str
) -> None:
    options = ("site", "--dir", str(catalog))
    process = scrapy("blackbox", "replay", *options, spider=spider)

    assert message in process.stdout
    assert process.returncode == 2
    assert "Traceback" not in process.stderr
