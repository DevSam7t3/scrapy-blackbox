"""Which requests are recorded, and that recording never disturbs the crawl."""

from __future__ import annotations

import gc
import weakref
from collections.abc import AsyncIterator, Iterator
from datetime import date
from inspect import isfunction
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request
from scrapy.http import Response
from scrapy.settings import BaseSettings, Settings

from scrapy_blackbox import Addon
from scrapy_blackbox.middlewares import CallbackObserver
from scrapy_blackbox.recorder import MAX_INTERNAL_ERRORS, Recorder, guarded
from scrapy_blackbox.store.reader import load_pages
from scrapy_blackbox.store.writer import RunWriter
from tests.conftest import Crawl
from tests.crawling import CrawlResult, SiteSpider
from tests.integration.conftest import Record, recorder_settings, recordings
from tests.integration.spiders import ProductSpider
from tests.recordings import everything_in, query
from tests.server import SECRET_COOKIE


def test_no_secret_reaches_the_file(
    crawl: Crawl, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secrets = [SECRET_COOKIE] + [f"secret-{number}-value" for number in range(9)]

    class SecretSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(
                self.site.url(f"/product?token={secrets[1]}&sid={secrets[2]}"),
                headers={"Authorization": secrets[3]},
                cookies={"session": secrets[4]},
                meta={
                    "password": secrets[5],
                    "login": secrets[6],
                    "nested": [{"api_key": secrets[7]}],
                    "headers": {"X-Api-Key": secrets[8]},
                    "blackbox": {"redact": ["login"]},
                },
                cb_kwargs={"access_token": secrets[9]},
            )

        def parse(self, response: Response, access_token: str) -> Iterator[Any]:
            yield {"url": response.url}

    settings = recorder_settings(tmp_path) | {"BLACKBOX_REDACT_PARAMS": ["sid"]}
    crawl(SecretSpider, settings)
    (path,) = recordings(tmp_path)
    (page,) = load_pages(path)

    content = everything_in(path)
    assert [secret for secret in secrets if secret in content] == []
    assert page.items == [{"url": page.url}]


def test_nothing_is_recorded_unless_enabled(crawl: Crawl, tmp_path: Path) -> None:
    settings = recorder_settings(tmp_path) | {"BLACKBOX_ENABLED": False}

    assert crawl(ProductSpider, settings).items()
    assert recordings(tmp_path) == []


def test_scrapy_internals_and_download_options_are_no_loss(record: Record) -> None:
    class OptionsSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(
                self.site.url("/product"),
                meta={
                    "_auth_proxy": "u:secret@proxy.example",
                    "cached_response": object(),
                    "referrer_policy": object(),
                    "blackbox": {"redact": ("login", "session")},
                },
            )

        def parse(self, response: Response) -> None:
            pass

    (page,) = load_pages(record(OptionsSpider))

    assert page.losses == []
    assert not {"_auth_proxy", "cached_response"} & page.meta.keys()


def test_losses_name_what_a_replay_cannot_restore(record: Record) -> None:
    class LossySpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(
                self.site.url("/product?token=secret"),
                body="form=1",
                meta={"day": date(2026, 12, 27), "object": object()},
                cb_kwargs={"password": "secret"},
            )

        def parse(self, response: Response, password: str) -> None:
            pass

    (page,) = load_pages(record(LossySpider))

    assert page.losses == [
        "meta['object']: not saved: its type is builtins:object",
        "cb_kwargs['password']: redacted",
        "url: redacted",
        "request method and body: not saved",
    ]


def test_an_invalid_setting_stops_the_spider(crawl: Crawl, tmp_path: Path) -> None:
    settings = recorder_settings(tmp_path) | {"BLACKBOX_RECORD": "everything"}

    with pytest.raises(ValueError, match="BLACKBOX_RECORD must be one of"):
        crawl(ProductSpider, settings)


def test_a_spider_can_enable_and_configure_the_recorder(
    crawl: Crawl, tmp_path: Path
) -> None:
    class ConfiguredSpider(ProductSpider):
        custom_settings = {  # noqa: RUF012
            "BLACKBOX_ENABLED": True,
            "BLACKBOX_DIR": str(tmp_path / "from-spider"),
        }

    settings = {"ADDONS": {Addon: 500}, "BLACKBOX_DIR": str(tmp_path / "from-project")}
    crawl(ConfiguredSpider, settings)

    (path,) = recordings(tmp_path)
    assert path.is_relative_to(tmp_path / "from-spider")


def test_the_command_line_wins_over_the_spider_and_the_project(
    crawl: Crawl, tmp_path: Path
) -> None:
    class ConfiguredSpider(ProductSpider):
        custom_settings = {"BLACKBOX_RECORD": "full"}  # noqa: RUF012

    project = recorder_settings(tmp_path) | {"BLACKBOX_RECORD": "none"}
    command_line = BaseSettings(project)
    command_line.set("BLACKBOX_RECORD", "none", priority="cmdline")

    from_project = crawl(ConfiguredSpider, project)
    from_command_line = crawl(ConfiguredSpider, command_line)

    assert from_project.stats["blackbox/pages_saved"] == 1
    assert from_command_line.stats["blackbox/requests_not_selected"] == 1


def test_unknown_settings_are_logged_when_the_spider_starts(
    crawl: Crawl, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    crawl(ProductSpider, recorder_settings(tmp_path) | {"BLACKBOX_TYPO": 1})

    assert "Unknown setting BLACKBOX_TYPO" in caplog.text


def test_a_disabled_addon_changes_no_settings() -> None:
    settings = Settings({"BLACKBOX_ENABLED": False, "BLACKBOX_RECORD": "everything"})
    before = settings.copy_to_dict()

    Addon().update_settings(settings)

    assert settings.copy_to_dict() == before


def test_a_component_that_is_listed_by_hand_follows_the_master_switch(
    crawl: Crawl, tmp_path: Path
) -> None:
    settings = {
        "SPIDER_MIDDLEWARES": {CallbackObserver: 1100},
        "BLACKBOX_DIR": str(tmp_path),
    }

    assert crawl(ProductSpider, settings).items()
    assert recordings(tmp_path) == []


class MarkedSpider(ProductSpider):
    """Requests one page for each value of the "blackbox" meta key."""

    marks: tuple[Any, ...] = ()

    async def start(self) -> AsyncIterator[Any]:
        for number, mark in enumerate(self.marks):
            meta = {} if mark is None else {"blackbox": mark}
            yield Request(self.site.url(f"/{number}"), meta=meta)


@pytest.mark.parametrize(
    ("level", "marks", "saved"),
    [
        ("full", (None, False), ["/0"]),
        ("none", (None, True), ["/1"]),
        ("none", (None, "events"), ["/1"]),
        ("events", (None, "none"), ["/0"]),
    ],
)
def test_metadata_and_settings_select_requests(
    crawl: Crawl, tmp_path: Path, level: str, marks: tuple[Any, ...], saved: list[str]
) -> None:
    class Spider(MarkedSpider):
        pass

    Spider.marks = marks
    result = crawl(Spider, recorder_settings(tmp_path) | {"BLACKBOX_RECORD": level})
    (path,) = recordings(tmp_path)

    for table in ("requests", "pages"):
        urls = [row["url"] for row in query(path, f"SELECT url FROM {table}")]
        assert ["/" + url.rpartition("/")[2] for url in urls] == saved
    assert result.stats["blackbox/requests_not_selected"] == 1


def test_the_events_level_saves_no_data(crawl: Crawl, tmp_path: Path) -> None:
    crawl(ProductSpider, recorder_settings(tmp_path) | {"BLACKBOX_RECORD": "events"})
    (path,) = recordings(tmp_path)
    (page,) = query(path, "SELECT * FROM pages")
    (item,) = query(path, "SELECT * FROM items")

    assert page["n_items"] == 1
    assert page["body_state"] == "off"
    assert page["input_meta_json"] is page["headers_json"] is None
    assert item["outcome"] == "scraped"
    assert item["data_json"] is item["final_json"] is None
    assert query(path, "SELECT * FROM bodies") == []


@pytest.mark.parametrize(
    ("settings", "state"),
    [
        ({"BLACKBOX_BODY": "none"}, "off"),
        ({"BLACKBOX_BODY": "all"}, "saved"),
        ({"BLACKBOX_BODY": "all", "BLACKBOX_MAX_BODY_KB": 0}, "too_large"),
        ({"BLACKBOX_BODY": "all", "BLACKBOX_CONTENT_TYPES": "x/y"}, "wrong_type"),
        ({"BLACKBOX_FIRST_N": 1}, "saved"),
        ({"BLACKBOX_FIRST_N": 0, "BLACKBOX_SAMPLE": 0}, "sampled_out"),
        ({"BLACKBOX_FIRST_N": 0, "BLACKBOX_SAMPLE": 1}, "saved"),
    ],
)
def test_the_state_of_a_body(
    crawl: Crawl, tmp_path: Path, settings: dict[str, Any], state: str
) -> None:
    crawl(ProductSpider, recorder_settings(tmp_path) | settings)
    (path,) = recordings(tmp_path)
    (page,) = query(path, "SELECT body_state, body_hash FROM pages")

    assert page["body_state"] == state
    assert (page["body_hash"] is not None) is (state == "saved")


def test_the_sample_is_the_same_in_every_run(crawl: Crawl, tmp_path: Path) -> None:
    class ManyPagesSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(60):
                # The address of the server changes, but not the key.
                meta = {"blackbox": {"key": f"page-{number}"}}
                yield Request(self.site.url(f"/{number}"), meta=meta)

    settings = {"BLACKBOX_FIRST_N": 0, "BLACKBOX_SAMPLE": 0.3}
    samples = []
    for run in ("first", "second"):
        crawl(ManyPagesSpider, recorder_settings(tmp_path / run) | settings)
        (path,) = recordings(tmp_path / run)
        sql = """
            SELECT requests.key FROM requests JOIN pages ON request_id = requests.id
            WHERE body_state = 'saved' ORDER BY requests.key
        """
        samples.append([row["key"] for row in query(path, sql)])

    assert samples[0] == samples[1]
    assert 5 < len(samples[0]) < 35


def test_a_page_that_does_not_fit_in_the_buffer_loses_only_its_body(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Recorder, "_buffer_size", 10)

    result = crawl(ProductSpider, recorder_settings(tmp_path))
    (path,) = recordings(tmp_path)

    assert query(path, "SELECT body_state FROM pages") == []
    assert result.items() == [{"name": "Relay", "price": "9.50"}]
    assert result.stats["blackbox/bodies_lost_to_full_buffer"] == 1
    assert result.stats["blackbox/rows_lost"] > 0


# Nothing that goes wrong in the recorder may reach the crawl.


class BusySpider(ProductSpider):
    """Uses every hook of the recorder."""

    async def start(self) -> AsyncIterator[Any]:
        yield {"from": "start"}
        yield Request(self.site.url("/product"))
        yield Request(self.site.url("/flaky"))
        yield Request(self.site.url("/missing"), errback=self.on_error)
        yield Request("http://127.0.0.1:1/", errback=self.on_error)

    async def parse(self, response: Response) -> AsyncIterator[Any]:  # type: ignore[override]
        inline = await Request(self.site.url("/inline"))
        yield {"from": "parse", "inline": inline.status}
        yield Request(self.site.url("/next"), callback=self.parse_next)

    def parse_next(self, response: Response) -> Iterator[Any]:
        yield {"from": "next"}
        raise ValueError("a bug in the spider")

    def on_error(self, failure: Any) -> Iterator[Any]:
        yield {"from": "errback"}


def crawl_busy_spider(crawl: Crawl, settings: dict[str, Any]) -> list[str]:
    result = crawl(BusySpider, settings | {"RETRY_TIMES": 1})
    return sorted(str(item) for item in result.items())


HOOKS = [
    name
    for name, value in vars(Recorder).items()
    if isfunction(value) and hasattr(value, "__wrapped__")
]

ITEMS_OF_BUSY_SPIDER = [
    "{'from': 'errback'}",
    "{'from': 'errback'}",
    "{'from': 'next'}",
    "{'from': 'parse', 'inline': 200}",
    "{'from': 'parse', 'inline': 200}",
    "{'from': 'start'}",
]


def test_the_recorder_does_not_change_the_items(crawl: Crawl, tmp_path: Path) -> None:
    assert crawl_busy_spider(crawl, {}) == ITEMS_OF_BUSY_SPIDER
    with_recorder = crawl_busy_spider(crawl, recorder_settings(tmp_path))
    assert with_recorder == ITEMS_OF_BUSY_SPIDER


@pytest.mark.parametrize("hook", HOOKS)
def test_an_error_in_any_hook_does_not_reach_the_crawl(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook: str
) -> None:
    def fail(self: Recorder, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("a bug in the recorder")

    monkeypatch.setattr(Recorder, hook, guarded(fail))

    items = crawl_busy_spider(crawl, recorder_settings(tmp_path))
    assert items == ITEMS_OF_BUSY_SPIDER


def test_the_recorder_turns_itself_off_after_many_errors(
    crawl: Crawl,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ManyPagesSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            for number in range(3 * MAX_INTERNAL_ERRORS):
                yield Request(self.site.url(f"/{number}"))

    def fail(*args: Any) -> None:
        raise RuntimeError("a bug in the recorder")

    monkeypatch.setattr(Recorder, "_create_page", fail)
    result = crawl(ManyPagesSpider, recorder_settings(tmp_path))
    (path,) = recordings(tmp_path)

    assert len(result.items()) == 3 * MAX_INTERNAL_ERRORS
    assert result.stats["blackbox/internal_errors"] == MAX_INTERNAL_ERRORS
    assert "is now off for the rest of the run" in caplog.text
    assert query(path, "SELECT finish_reason FROM run") == [
        {"finish_reason": "finished"}
    ]


def test_a_full_disk_does_not_stop_the_crawl(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(RunWriter, "_write", fail)

    result = crawl(ProductSpider, recorder_settings(tmp_path))

    assert result.items() == [{"name": "Relay", "price": "9.50"}]
    assert result.stats["blackbox/rows_lost"] > 0


def test_a_folder_that_cannot_be_written_does_not_stop_the_crawl(
    crawl: Crawl, tmp_path: Path
) -> None:
    blocker = tmp_path / "file"
    blocker.touch()

    result: CrawlResult = crawl(ProductSpider, recorder_settings(blocker / "folder"))

    assert result.items() == [{"name": "Relay", "price": "9.50"}]
    assert result.stats["blackbox/internal_errors"] == 1


def test_no_response_stays_in_memory(crawl: Crawl, tmp_path: Path) -> None:
    """Scrapy pauses the crawl when too many responses are still in memory."""
    responses: list[weakref.ref[Response]] = []

    class ManyEndingsSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            for path in ("/good", "/bad-item", "/crash", "/empty"):
                yield Request(self.site.url(path))

        def parse(self, response: Response) -> Iterator[Any]:
            responses.append(weakref.ref(response))
            if response.url.endswith("/good"):
                yield {"a": 1}
            elif response.url.endswith("/bad-item"):
                yield 42
            elif response.url.endswith("/crash"):
                yield {"a": 1}
                raise ValueError

    def alive(settings: dict[str, Any]) -> list[str]:
        responses.clear()
        gc.collect()
        gc.disable()
        try:
            result = crawl(ManyEndingsSpider, settings)
            # The test harness keeps every signal, and with it the response.
            result.events.clear()
            return sorted(r.url for ref in responses if (r := ref()) is not None)
        finally:
            gc.enable()

    without = [url.rpartition("/")[2] for url in alive({})]
    settings = recorder_settings(tmp_path)
    with_recorder = [url.rpartition("/")[2] for url in alive(settings)]

    assert set(with_recorder) <= set(without)
