"""Wrapping parsel's Selector.xpath finds selectors that match nothing."""

from __future__ import annotations

import asyncio
import inspect
import traceback
from collections.abc import Callable
from typing import Any

import pytest
from parsel import Selector
from scrapy.http import HtmlResponse
from web_poet import HttpResponse

from tests.scrapy_facts import shop_parsing
from tests.server import PRODUCT_PAGE

URL = "http://shop.example/product"


@pytest.fixture
def empty_matches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The source lines in shop_parsing whose selector matched nothing."""
    lines: list[str] = []
    original = Selector.xpath

    def tracked(self: Selector, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        if not result:
            frames = traceback.extract_stack()
            project = [f for f in frames if f.filename == shop_parsing.__file__]
            lines.append(project[-1].line or "")
        return result

    monkeypatch.setattr(Selector, "xpath", tracked)
    return lines


def html_response() -> HtmlResponse:
    return HtmlResponse(URL, body=PRODUCT_PAGE, encoding="utf-8")


def broken_line(function: Callable[..., Any]) -> str:
    source = inspect.getsource(function).splitlines()
    (line,) = (line.strip() for line in source if "BROKEN" in line)
    return line


@pytest.mark.parametrize(
    ("callback", "broken"),
    [
        (shop_parsing.plain_callback, shop_parsing.plain_callback),
        (shop_parsing.nested_selector, shop_parsing.nested_selector),
        (shop_parsing.helper_function, shop_parsing.read_price),
        (shop_parsing.item_loader, shop_parsing.item_loader),
    ],
)
def test_the_line_is_found(
    empty_matches: list[str],
    callback: Callable[..., Any],
    broken: Callable[..., Any],
) -> None:
    callback(html_response())

    assert empty_matches == [broken_line(broken)]


def test_the_line_is_found_in_an_async_callback(empty_matches: list[str]) -> None:
    asyncio.run(shop_parsing.async_callback(html_response()))

    assert empty_matches == [broken_line(shop_parsing.async_callback)]


def test_the_line_is_found_in_a_page_object(empty_matches: list[str]) -> None:
    page = shop_parsing.ShopPage(HttpResponse(URL, body=PRODUCT_PAGE.encode()))

    assert page.price is None
    assert empty_matches == [broken_line(shop_parsing.ShopPage)]


def test_declarative_page_object_selectors_are_not_tracked(
    empty_matches: list[str],
) -> None:
    """A known gap: these selectors never reach parsel."""
    response = HttpResponse(URL, body=PRODUCT_PAGE.encode())
    page = shop_parsing.DeclarativeShopPage(response)

    assert (page.name, page.price) == ("Relay", None)
    assert empty_matches == []


def test_only_the_first_empty_step_of_a_chain_is_reported(
    empty_matches: list[str],
) -> None:
    """parsel never calls xpath for the steps after an empty result."""
    shop_parsing.chain_after_empty_result(html_response())

    assert empty_matches == [broken_line(shop_parsing.chain_after_empty_result)]
