from __future__ import annotations

import json
from typing import Any

import pytest
from scrapy.settings import Settings

from scrapy_blackbox.config import Config
from scrapy_blackbox.options import BodyMode, RecordLevel
from scrapy_blackbox.policy import Policy, with_inherited
from scrapy_blackbox.rules import read_rules

URL = "https://www.shop.example/product/1?page=2"


def policy(*rules: dict[str, Any], **settings: Any) -> Policy:
    names = {f"BLACKBOX_{name.upper()}": value for name, value in settings.items()}
    return Policy(
        Config.from_settings(Settings({"BLACKBOX_RULES": list(rules)} | names))
    )


@pytest.mark.parametrize(
    ("matchers", "fits"),
    [
        ({"callback": "parse_product"}, True),
        ({"callback": "parse"}, False),
        ({"url": r"/product/\d+"}, True),
        ({"url": r"^/product/"}, False),
        ({"domain": "shop.example"}, True),
        ({"domain": "WWW.Shop.example."}, True),
        ({"domain": "*.shop.example"}, True),
        ({"domain": "hop.example"}, False),
        ({"callback": " parse_product "}, True),
        ({"tag": "relays"}, True),
        ({"tag": "lamps"}, False),
        ({"callback": "parse_product", "tag": "relays"}, True),
        ({"callback": "parse_product", "tag": "lamps"}, False),
    ],
)
def test_all_matchers_of_a_rule_must_fit(matchers: dict[str, str], fits: bool) -> None:
    decision = policy(matchers | {"record": "none"}).decide(
        {"tags": ["relays"]}, url=URL, callback="parse_product"
    )

    assert (decision.record is RecordLevel.NONE) == fits


def test_the_first_rule_that_fits_wins() -> None:
    rules = policy(
        {"url": "nothing"}, {"url": "/product/"}, {"url": "/", "body": "all"}
    )

    # The second one has no options, so it protects these pages from the third one.
    assert rules.decide(url=URL).body is BodyMode.SMART
    assert rules.decide(url="https://a.example/").body is BodyMode.ALL


def test_the_url_of_a_rule_is_searched_in_the_key() -> None:
    rules = policy({"url": "/product/", "record": "none"})
    gateway = "https://gateway.example/fetch"

    assert rules.decide({"key": URL}, url=gateway).record is RecordLevel.NONE
    assert rules.decide({"key": "x"}, url=URL).record is RecordLevel.FULL


def test_metadata_wins_over_rules_and_rules_over_settings() -> None:
    rule = {"url": "/", "record": "events", "sample": 0.5, "tags": ["rule"]}
    rules = policy(rule, record="failures", sample=0.1, body="none")

    decision = rules.decide({"record": "full"}, url=URL)

    assert decision.record is RecordLevel.FULL
    assert (decision.sample, decision.tags) == (0.5, ("rule",))
    assert decision.body is BodyMode.NONE


def test_a_redirect_keeps_the_rule() -> None:
    rules = policy({"url": "/product/", "record": "none"})
    first = rules.decide(url=URL)

    assert rules.decide(url="https://shop.example/p/1", earlier=first).record == "none"


@pytest.mark.parametrize(
    ("rules", "problem"),
    [
        ("text", "the same as JSON"),
        ({"url": "/"}, "a list of rules"),
        (["/product/"], "rule 1: it is not a dict"),
        ([{"record": "none"}], "rule 1: it needs at least one of"),
        ([{"url": "/"}, {"url": "("}], "rule 2: '(' is not a regular expression"),
        ([{"url": "a{99999999999999999999}"}], "is not a regular expression"),
        ([{"calback": "parse", "url": "/"}], "unknown name 'calback'"),
        ([{"domian": "a.example"}], "unknown name 'domian'"),
        ([{"url": "/", "record": "everything"}], "'everything' is not allowed"),
        ([{"url": "/", "redact": ["a"]}], "unknown name 'redact'"),
        ([{"callback": 5}], "'callback' needs a text"),
        ([{"domain": "https://shop.example/"}], "is not a domain"),
    ],
)
def test_a_mistake_stops_the_spider(rules: Any, problem: str) -> None:
    with pytest.raises(ValueError, match="BLACKBOX_RULES must be") as error:
        Config.from_settings(Settings({"BLACKBOX_RULES": rules}))

    assert problem in str(error.value)


def test_rules_can_come_from_the_command_line() -> None:
    text = json.dumps([{"callback": "parse", "record": "events"}])

    config = Config.from_settings(Settings({"BLACKBOX_RULES": text}))

    assert config.rules == read_rules([{"callback": "parse", "record": "events"}])


# What a request passes on to the ones that its callback yields


def test_options_are_passed_on_without_the_ones_for_one_page() -> None:
    parent = {"record": "events", "key": "k", "note": "n", "inherit": True}

    decision = policy().decide(parent)
    not_passed_on = policy().decide(parent | {"inherit": False})

    assert decision.passed_on == {"record": "events", "inherit": True}
    assert not_passed_on.passed_on is None


@pytest.mark.parametrize(
    ("own", "merged"),
    [
        (None, {"record": "events", "redact": ["a"]}),
        ({"record": "full"}, {"record": "full", "redact": ["a"]}),
        (False, {"record": "none", "redact": ["a"]}),
        ("full", {"record": "full", "redact": ["a"]}),
        ({"redact": "b"}, {"record": "events", "redact": ["a", "b"]}),
        (5, None),
    ],
)
def test_the_own_options_of_a_request_win(own: Any, merged: Any) -> None:
    passed_on = {"record": "events", "redact": ["a"]}

    assert with_inherited(passed_on, own) == merged
    assert passed_on == {"record": "events", "redact": ["a"]}


def test_an_unclear_secret_also_stops_the_children() -> None:
    parent = policy().decide({"redact": 5, "inherit": True})
    assert parent.passed_on is not None

    for own in (None, {"redact": ["a"]}, {"record": "full"}):
        child = policy().decide(with_inherited(parent.passed_on, own))
        assert child.record is RecordLevel.NONE


def test_children_do_not_share_a_list() -> None:
    passed_on = {"tags": ["a"]}
    first, second = with_inherited(passed_on, None), with_inherited(passed_on, None)
    assert first is not None
    first["tags"].append("b")

    assert (passed_on, second) == ({"tags": ["a"]}, {"tags": ["a"]})


def test_a_domain_can_have_other_letters() -> None:
    rules = policy({"domain": "münchen.example", "record": "none"})

    assert rules.decide(url="http://xn--mnchen-3ya.example/").record == "none"
