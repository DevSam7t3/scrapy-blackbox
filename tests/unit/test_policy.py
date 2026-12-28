from __future__ import annotations

import logging
from typing import Any

import pytest

from scrapy_blackbox.config import Config
from scrapy_blackbox.options import BodyMode, RecordLevel
from scrapy_blackbox.policy import Decision, Policy

CONFIG = Config(record=RecordLevel.EVENTS, body=BodyMode.SMART, sample=0.2)
FROM_SETTINGS = Decision(RecordLevel.EVENTS, BodyMode.SMART, 0.2)


def test_settings_apply_without_metadata() -> None:
    assert Policy(CONFIG).decide() == FROM_SETTINGS


@pytest.mark.parametrize(
    ("meta_value", "record", "body"),
    [
        (True, RecordLevel.FULL, BodyMode.ALL),
        (False, RecordLevel.NONE, BodyMode.SMART),
        ("full", RecordLevel.FULL, BodyMode.SMART),
        ({"record": "failures"}, RecordLevel.FAILURES, BodyMode.SMART),
        # Options merge one by one.
        ({"body": "none"}, RecordLevel.EVENTS, BodyMode.NONE),
        ({}, RecordLevel.EVENTS, BodyMode.SMART),
    ],
)
def test_metadata_wins_over_settings(
    meta_value: Any, record: RecordLevel, body: BodyMode
) -> None:
    decision = Policy(CONFIG).decide(meta_value)

    assert (decision.record, decision.body, decision.sample) == (record, body, 0.2)


def test_metadata_can_set_every_option() -> None:
    options = {
        "record": "full",
        "body": "all",
        "sample": 1,
        "key": "https://shop.example/p/123",
        "tags": ["men's [shoes]"],
        "note": "price sometimes missing",
        "required": ["price"],
        "redact": ["session"],
    }

    assert Policy(CONFIG).decide(options) == Decision(
        record=RecordLevel.FULL,
        body=BodyMode.ALL,
        sample=1.0,
        key="https://shop.example/p/123",
        tags=("men's [shoes]",),
        note="price sometimes missing",
        required=("price",),
        redact=("session",),
    )


@pytest.mark.parametrize(
    "meta_value",
    [
        5,
        ["full"],
        "everything",
        {"record": "everything"},
        {"record": []},
        {"sample": 2},
        {"sample": True},
        {"sample": "0.5"},
        {"sample": float("nan")},
        {"key": 5},
        {"tags": "relays"},
        {"required": [1]},
        {"inherit": "yes"},
        # This option belongs to a later version.
        {"report": True},
    ],
)
def test_a_bad_value_is_ignored_with_a_warning(
    meta_value: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        decision = Policy(CONFIG).decide(meta_value)

    assert decision == FROM_SETTINGS
    assert len(caplog.records) == 1


def test_good_options_survive_a_bad_one_and_only_one_warning_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policy = Policy(CONFIG)

    with caplog.at_level(logging.WARNING):
        decisions = [policy.decide({"body": "all", "typo": 1}) for _ in range(3)]

    assert {decision.body for decision in decisions} == {BodyMode.ALL}
    assert len(caplog.records) == 1


def test_one_name_to_hide_can_be_given_without_a_list() -> None:
    assert Policy(CONFIG).decide({"redact": "login"}).redact == ("login",)


def test_nothing_is_saved_when_it_is_unclear_what_to_hide(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policy = Policy(CONFIG)

    with caplog.at_level(logging.WARNING):
        policy.decide({"typo": 1})
        decision = policy.decide({"redact": 5, "record": "full"})

    assert decision.record is RecordLevel.NONE
    # It is logged even though another mistake was logged before.
    assert "are not recorded" in caplog.records[-1].getMessage()


def test_required_fields_come_from_metadata_first() -> None:
    config = Config(required_fields={"ProductItem": ("price",), "*": ("name",)})
    policy = Policy(config)
    from_settings = policy.decide()
    from_metadata = policy.decide({"required": ["sku"]})
    nothing_required = policy.decide({"required": []})

    assert policy.required_fields(from_settings, "ProductItem") == {"price", "name"}
    assert policy.required_fields(from_settings, "OtherItem") == {"name"}
    assert policy.required_fields(from_metadata, "ProductItem") == {"sku"}
    assert policy.required_fields(nothing_required, "ProductItem") == frozenset()


@pytest.mark.parametrize(
    ("content_type", "is_text", "problem"),
    [
        ("text/html; charset=utf-8", True, None),
        ("Application/JSON", True, None),
        ("application/ld+json", True, None),
        ("TEXT/HTML", True, None),
        ("application/xhtml+xml", True, None),
        ("image/png", False, "wrong_type"),
        ("application/pdf", False, "wrong_type"),
        ("", True, None),
        ("", False, "wrong_type"),
    ],
)
def test_only_text_bodies_are_allowed(
    content_type: str, is_text: bool, problem: str | None
) -> None:
    assert Policy(Config()).body_problem(content_type, 10, is_text) == problem


def test_the_largest_allowed_body() -> None:
    policy = Policy(Config(max_body_kb=1))

    assert policy.body_problem("text/html", 1024, is_text=True) is None
    assert policy.body_problem("text/html", 1025, is_text=True) == "too_large"
