"""What the recorder saves, and that it never disturbs the crawl."""

from __future__ import annotations

import gc
import weakref
from collections.abc import AsyncIterator, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request, Spider
from scrapy.http import Response
from scrapy.settings import BaseSettings, Settings

from scrapy_blackbox import Addon
from scrapy_blackbox.middleware import RecorderSpiderMiddleware
from scrapy_blackbox.store import PageWriter, load_pages
from tests.conftest import Crawl
from tests.crawling import SiteSpider
from tests.integration.conftest import Record, recorder_settings, recordings
from tests.integration.spiders import ProductSpider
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

    # The body is compressed in the file, so look at the loaded page as well.
    content = path.read_bytes().decode("latin-1") + repr(page)
    assert [secret for secret in secrets if secret in content] == []
    assert page.items == [{"url": page.url}]


def test_nothing_is_recorded_unless_enabled(crawl: Crawl, tmp_path: Path) -> None:
    settings = recorder_settings(tmp_path) | {"BLACKBOX_ENABLED": False}

    assert crawl(ProductSpider, settings).items()
    assert recordings(tmp_path) == []


class NotAnItemSpider(SiteSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        yield 42


class FailingCallbackSpider(SiteSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        yield {"value": 1}
        raise ValueError


class NestedFunctionCallbackSpider(SiteSpider):
    async def start(self) -> AsyncIterator[Any]:
        def parse_nested(response: Response) -> Iterator[Any]:
            yield {"value": 1}

        yield Request(self.site.url("/product"), callback=parse_nested)


@pytest.mark.parametrize(
    "spider", [NotAnItemSpider, FailingCallbackSpider, NestedFunctionCallbackSpider]
)
def test_a_page_that_cannot_be_recorded_is_counted_and_the_crawl_goes_on(
    crawl: Crawl, tmp_path: Path, spider: type[Spider]
) -> None:
    result = crawl(spider, recorder_settings(tmp_path))

    assert len(result.items()) == 1
    assert result.stats["blackbox/pages_skipped"] == 1
    assert "blackbox/pages_recorded" not in result.stats


def test_a_folder_that_cannot_be_written_does_not_stop_the_crawl(
    crawl: Crawl, tmp_path: Path
) -> None:
    blocker = tmp_path / "file"
    blocker.touch()

    result = crawl(ProductSpider, recorder_settings(blocker / "folder"))

    assert result.items() == [{"name": "Relay", "price": "9.50"}]
    assert result.stats["blackbox/pages_skipped"] == 1


def test_an_error_while_saving_does_not_reach_the_crawl(
    crawl: Crawl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(PageWriter, "add", fail)

    result = crawl(ProductSpider, recorder_settings(tmp_path))

    assert result.items() == [{"name": "Relay", "price": "9.50"}]
    assert result.stats["blackbox/pages_skipped"] == 1


class StopsEarly:
    async def process_spider_output(
        self, response: Response, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        async for output in result:
            yield output
            return


class FailsEarly:
    async def process_spider_output(
        self, response: Response, result: AsyncIterator[Any]
    ) -> AsyncIterator[Any]:
        async for output in result:
            yield output
            raise ValueError("another middleware failed")


@pytest.mark.parametrize("middleware", [StopsEarly, FailsEarly])
def test_a_page_that_another_middleware_cuts_short_is_counted(
    crawl: Crawl, tmp_path: Path, middleware: type
) -> None:
    class TwoItemsSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"number": 1}
            yield {"number": 2}

    settings = recorder_settings(tmp_path) | {"SPIDER_MIDDLEWARES": {middleware: 900}}
    result = crawl(TwoItemsSpider, settings)

    assert len(result.items()) == 1
    assert result.stats["blackbox/pages_skipped"] == 1


def test_errback_output_is_not_saved_as_callback_output(
    crawl: Crawl, tmp_path: Path
) -> None:
    class RejectResponse:
        def process_spider_input(self, response: Response) -> None:
            raise ValueError("rejected")

    class ErrbackSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), errback=self.on_error)

        def on_error(self, failure: Any) -> Iterator[Any]:
            yield {"from": "errback"}

    # Closer to the spider than Scrapy's own middlewares.
    middlewares = {"SPIDER_MIDDLEWARES": {RejectResponse: 1200}}
    result = crawl(ErrbackSpider, recorder_settings(tmp_path) | middlewares)
    (path,) = recordings(tmp_path)

    assert result.items() == [{"from": "errback"}]
    assert load_pages(path) == []


def test_none_is_ignored_and_arguments_are_saved_before_they_change(
    record: Record,
) -> None:
    class ChangingSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), cb_kwargs={"tags": []})

        def parse(self, response: Response, tags: list[str]) -> Iterator[Any]:
            tags.append("changed")
            yield None
            yield {"tags": tags}

    (page,) = load_pages(record(ChangingSpider))

    assert page.cb_kwargs == {"tags": []}
    assert page.items == [{"tags": ["changed"]}]


def test_a_page_that_cannot_be_saved_does_not_stay_in_memory(
    crawl: Crawl, tmp_path: Path
) -> None:
    """Scrapy pauses the crawl when too many responses are still in memory."""
    responses: list[weakref.ref[Response]] = []

    class BadItemSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            responses.append(weakref.ref(response))
            yield 42

    gc.disable()
    try:
        result = crawl(BadItemSpider, recorder_settings(tmp_path))
        # The test harness keeps every signal, and with it the response.
        result.events.clear()
        alive = [response for response in responses if response() is not None]
    finally:
        gc.enable()

    assert len(responses) == 1
    assert alive == []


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


@pytest.mark.parametrize(
    ("settings", "meta"),
    [
        ({}, {"blackbox": False}),
        ({}, {"blackbox": "events"}),
        ({}, {"blackbox": {"body": "none"}}),
        ({"BLACKBOX_RECORD": "none"}, {}),
    ],
)
def test_a_request_that_is_not_selected_is_only_counted(
    crawl: Crawl, tmp_path: Path, settings: dict[str, Any], meta: dict[str, Any]
) -> None:
    class MetaSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), meta=meta)

    result = crawl(MetaSpider, recorder_settings(tmp_path) | settings)

    assert result.stats["blackbox/pages_not_selected"] == 1
    assert "blackbox/pages_recorded" not in result.stats


def test_metadata_can_select_a_request_that_the_settings_do_not(
    crawl: Crawl, tmp_path: Path
) -> None:
    class MarkedSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/marked"), meta={"blackbox": True})
            yield Request(self.site.url("/other"))

    settings = recorder_settings(tmp_path) | {"BLACKBOX_RECORD": "none"}
    result = crawl(MarkedSpider, settings)

    assert result.stats["blackbox/pages_recorded"] == 1
    assert result.stats["blackbox/pages_not_selected"] == 1


def test_metadata_cannot_get_around_the_size_limit(
    crawl: Crawl, tmp_path: Path
) -> None:
    class MarkedSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"), meta={"blackbox": True})

    settings = recorder_settings(tmp_path) | {"BLACKBOX_MAX_BODY_KB": 0}
    result = crawl(MarkedSpider, settings)

    assert result.stats["blackbox/pages_skipped"] == 1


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

    assert from_project.stats["blackbox/pages_recorded"] == 1
    assert from_command_line.stats["blackbox/pages_not_selected"] == 1


def test_a_recorder_that_is_listed_by_hand_follows_the_master_switch(
    crawl: Crawl, tmp_path: Path
) -> None:
    settings = {
        "SPIDER_MIDDLEWARES": {RecorderSpiderMiddleware: 1100},
        "BLACKBOX_DIR": str(tmp_path),
    }

    assert crawl(ProductSpider, settings).items()
    assert recordings(tmp_path) == []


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
