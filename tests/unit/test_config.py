from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from scrapy.settings import Settings

from scrapy_blackbox.config import (
    Config,
    is_enabled,
    recordings_folder,
    warn_about_unknown_settings,
)
from scrapy_blackbox.options import BodyMode, RecordLevel


def test_defaults_apply_without_settings() -> None:
    assert Config.from_settings(Settings()) == Config()


def test_every_setting_can_be_given_as_text_on_the_command_line() -> None:
    config = Config.from_settings(
        Settings(
            {
                "BLACKBOX_RECORD": "failures",
                "BLACKBOX_BODY": "all",
                "BLACKBOX_SAMPLE": "0.5",
                "BLACKBOX_FIRST_N": "3",
                "BLACKBOX_REQUIRED_FIELDS": '{"*": ["name"]}',
                "BLACKBOX_IGNORE_FIELDS": "scraped_at, id",
                "BLACKBOX_EMPTY_IS_FAILURE": "False",
                "BLACKBOX_DIR": "recordings",
                "BLACKBOX_KEEP_RUNS": "2",
                "BLACKBOX_MAX_BODY_KB": "1",
                "BLACKBOX_MAX_RUN_MB": "2",
                "BLACKBOX_BUFFER_MB": "3",
                "BLACKBOX_CONTENT_TYPES": "text/html",
                "BLACKBOX_REDACT_HEADERS": "X-Token",
                "BLACKBOX_REDACT_PARAMS": "sid",
                "BLACKBOX_REDACT_META": "login",
            }
        )
    )

    assert config == Config(
        record=RecordLevel.FAILURES,
        body=BodyMode.ALL,
        sample=0.5,
        first_n=3,
        required_fields={"*": ("name",)},
        ignore_fields=("scraped_at", "id"),
        empty_is_failure=False,
        dir="recordings",
        keep_runs=2,
        max_body_kb=1,
        max_run_mb=2,
        buffer_mb=3,
        content_types=("text/html",),
        redact_headers=("X-Token",),
        redact_params=("sid",),
        redact_meta=("login",),
    )


@pytest.mark.parametrize(
    ("name", "value", "allowed"),
    [
        ("BLACKBOX_RECORD", "everything", "'none', 'failures', 'events', 'full'"),
        ("BLACKBOX_BODY", True, "'none', 'smart', 'all'"),
        ("BLACKBOX_SAMPLE", 1.5, "from 0 to 1"),
        ("BLACKBOX_SAMPLE", "nan", "from 0 to 1"),
        ("BLACKBOX_SAMPLE", True, "from 0 to 1"),
        ("BLACKBOX_FIRST_N", -1, "0 or more"),
        ("BLACKBOX_FIRST_N", 2.5, "whole number"),
        ("BLACKBOX_KEEP_RUNS", 0, "1 or more"),
        ("BLACKBOX_KEEP_RUNS", [], "1 or more"),
        ("BLACKBOX_REQUIRED_FIELDS", {"Item": "price"}, "a dict such as"),
        ("BLACKBOX_REQUIRED_FIELDS", "not json", "a dict such as"),
        ("BLACKBOX_IGNORE_FIELDS", [1], "a list of names"),
        ("BLACKBOX_IGNORE_FIELDS", 5, "a list of names"),
        ("BLACKBOX_EMPTY_IS_FAILURE", "maybe", "True or False"),
        ("BLACKBOX_DIR", " ", "the path of a folder"),
        ("BLACKBOX_DIR", b"x", "the path of a folder"),
        ("BLACKBOX_EMPTY_IS_FAILURE", [], "True or False"),
        ("BLACKBOX_MAX_RUN_MB", 0, "1 or more"),
        # These look like a list, and would otherwise protect nothing.
        ("BLACKBOX_REDACT_META", "['login']", "a list of names"),
        ("BLACKBOX_REDACT_META", ['"login"'], "a list of names"),
    ],
)
def test_an_invalid_value_names_the_setting_and_what_is_allowed(
    name: str, value: Any, allowed: str
) -> None:
    with pytest.raises(ValueError, match=name) as error:
        Config.from_settings(Settings({name: value}))

    assert allowed in str(error.value)
    assert repr(value) in str(error.value)


@pytest.mark.parametrize("value", ["maybe", []])
def test_an_invalid_master_switch_is_named(value: Any) -> None:
    with pytest.raises(ValueError, match="BLACKBOX_ENABLED must be True or False"):
        is_enabled(Settings({"BLACKBOX_ENABLED": value}))


@pytest.mark.parametrize(
    "value", ['["login", "sid"]', " login ,sid", ["login ", "sid"]]
)
def test_a_list_can_be_written_in_several_ways(value: Any) -> None:
    config = Config.from_settings(Settings({"BLACKBOX_REDACT_META": value}))

    assert config.redact_meta == ("login", "sid")


def test_the_folder_can_be_in_the_home_folder() -> None:
    config = Config.from_settings(Settings({"BLACKBOX_DIR": "~/recordings"}))

    assert config.dir == str(Path.home() / "recordings")


def test_several_spiders_can_start_at_once_in_a_new_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []

    def data_path(path: str) -> str:
        calls.append(path)
        if len(calls) == 1:
            # What Scrapy raises if another process creates .scrapy meanwhile.
            raise FileExistsError
        return str(tmp_path / path)

    monkeypatch.setattr("scrapy_blackbox.config.data_path", data_path)

    assert recordings_folder(Config()) == tmp_path / "blackbox"


def test_unknown_settings_are_named(caplog: pytest.LogCaptureFixture) -> None:
    settings = {
        "BLACKBOX_REPORT_AUTO": [],
        "BLACKBOX_RECORD": "full",
        "BLACKBOX_REPLAY": True,
        "OTHER": 1,
    }

    with caplog.at_level(logging.WARNING):
        warn_about_unknown_settings(Settings(settings))

    assert [record.getMessage() for record in caplog.records] == [
        "Unknown setting BLACKBOX_REPORT_AUTO. It has no effect."
    ]
