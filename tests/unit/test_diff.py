from __future__ import annotations

import ast
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from scrapy_blackbox.codec import TYPE, VALUE
from scrapy_blackbox.diff import Cause, Example, compare, suggest
from scrapy_blackbox.diff.outline import compare_around
from scrapy_blackbox.diff.scope import find_scope
from scrapy_blackbox.diff.search import Place, find_value, looks_like, spellings
from scrapy_blackbox.diff.suggest import Query
from scrapy_blackbox.diff.tree import Node, parse, title
from scrapy_blackbox.store.runs import Run, Status

RUN = Run(Path("run.db"), Status.FINISHED, 0)


def html(text: str) -> Node:
    tree = parse(text, "HtmlResponse")
    assert tree is not None
    return tree


def paths(places: list[Place]) -> list[str]:
    return [" > ".join(place.path[2:]) for place in places]


PRODUCT = """
<title>Relay</title><div class="product" id="main"><h1>Relay</h1>
<p class="price old">£<b>45</b>.17</p>
<a href="../p/1">More</a><meta itemprop="sku" content="R-1"></div>
"""


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ("£45.17", "div#main.product > p.old.price"),
        (45.17, "div#main.product > p.old.price"),
        ("relay", "div#main.product > h1"),
        ("R-1", 'div#main.product > meta[itemprop="sku"] > @content'),
        ("http://a.example/p/1", "div#main.product > a > @href"),
        (["", "Relay"], "div#main.product > h1"),
        ({TYPE: "decimal", VALUE: "45.17"}, "div#main.product > p.old.price"),
    ],
)
def test_finds_a_value(value: Any, path: str) -> None:
    places = find_value(html(PRODUCT), value, "x", "http://a.example/c/2")

    assert path in paths(places)


@pytest.mark.parametrize("value", [None, True, "", "nothing like it", 5.17, 4])
def test_does_not_find_what_is_not_there(value: Any) -> None:
    assert find_value(html(PRODUCT), value, "x", "http://a.example/") == []


def test_the_name_of_the_field_decides_between_several_places() -> None:
    tree = html("<i>7.50</i><i class='sale-price'>7.50</i><script>p = 7.50</script>")

    first, second, code = find_value(tree, "7.50", "sale_price", "")

    assert first.node.label == "i.sale-price"
    assert second.node.label == "i"
    assert code.node.is_code


def test_other_ways_to_write_a_number() -> None:
    assert {"1234.5", "1,234.50", "1.234,50", "1234,50"} <= set(spellings(1234.5))
    assert "3" in spellings(3.0)


@pytest.mark.parametrize(
    ("text", "example", "fits"),
    [
        ("£11", "£9.50", True),
        ("9,50 EUR", "£9.50", True),
        ("Sold out", "£9.50", False),
        ("Only 3 left, order soon", "£9.50", False),
        ("Sensor", "Relay", True),
        ("The Shining", "The Hunger Games #1", True),
        ("", "Relay", False),
    ],
)
def test_another_value_of_the_same_kind(text: str, example: str, fits: bool) -> None:
    assert looks_like(text, example) == fits


@pytest.mark.parametrize(
    ("text", "value"),
    [("Reduced offers", "red"), ("12345", "234"), ("Relayed", "relay")],
)
def test_a_piece_of_a_word_is_no_value(text: str, value: str) -> None:
    assert find_value(html(f"<p>{text}</p>"), value, "x", "") == []


def test_a_piece_of_text_without_spaces() -> None:
    assert find_value(
        html("<p>\u65e5\u672c\u8a9e\u7248</p>"), "\u65e5\u672c\u8a9e", "x", ""
    )


def test_a_renamed_class() -> None:
    good = html("<div class=a><h1></h1><p class=price>5 EUR</p></div><footer/>")
    bad = html("<div class=a><h1></h1><p class=cost>5 EUR</p></div><nav/>")
    (good_place,) = find_value(good, "5 EUR", "price", "")
    (bad_place,) = find_value(bad, "5 EUR", "price", "")

    surroundings, lines = compare_around(good_place, bad, bad_place)

    assert surroundings == ["html", "body", "div.a"]
    assert [(line.sign, line.text, line.is_value) for line in lines] == [
        (" ", "div.a", False),
        (" ", "  h1", False),
        ("-", "  p.price", True),
        ("+", "  p.cost", True),
    ]


def test_the_nearest_difference_counts() -> None:
    inside = "<ul><li></ul><div class=a><p class=price>5 EUR</p></div>"
    good = html(f"<main>{inside}</main>")
    bad = html(f"<section>{inside}</section>")
    (good_place,) = find_value(good, "5 EUR", "price", "")
    (bad_place,) = find_value(bad, "5 EUR", "price", "")

    # Around the price nothing is different, but further outside it is.
    surroundings, lines = compare_around(good_place, bad, bad_place)

    assert surroundings == ["html", "body"]
    assert ("-", "  main") in [(line.sign, line.text) for line in lines]


def test_the_same_structure_has_no_differences() -> None:
    good, bad = html("<p class=a>1 EUR</p>"), html("<p class=a>2 EUR</p>")
    (place,) = find_value(good, "1 EUR", "x", "")

    assert compare_around(place, bad)[1] == []


def test_json_data() -> None:
    tree = parse('{"items": [{"price": 5.25, "name": "Relay"}]}', "JsonResponse")
    assert tree is not None

    (place,) = find_value(tree, 5.25, "price", "")

    assert place.path == ["$", '"items"', "[]", '"price"']


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("{", "JsonResponse"),
        ("x", "TextResponse"),
        ("", "HtmlResponse"),
        ("[" * 9999, "JsonResponse"),
    ],
)
def test_pages_without_structure(text: str, kind: str) -> None:
    assert parse(text, kind) is None


def test_strange_pages() -> None:
    deep = html("<div>" * 3000 + "x" + "\0\ud800")
    assert title(deep) == ""
    assert sum(1 for _ in deep.walk()) > 100

    xml = parse('<a xmlns="http://x.example/"><b>text</b></a>', "XmlResponse")
    assert xml is not None
    assert [node.label for node in xml.walk()] == ["a", "b"]


def example(
    body: str, field: str, data: Any, others: Any = (), kind: str = "HtmlResponse"
) -> Example:
    page = {
        "id": 1,
        "url": "http://a.example/p/1",
        "status": 200,
        "response_class": kind,
        "body_state": "saved",
    }
    return Example(
        RUN,
        page,
        field,
        "dict",
        0,
        value=data.get(field),
        body=body,
        data=data,
        neighbours=list(others),
    )


SHOP = """<title>{title}</title><nav><a class=home>Shop</a><a>Acme</a></nav>
<div class=product><h1 class=name>Relay</h1><span class=maker>Acme</span>
{price}<b class=q>1</b></div><div class=related><p class=other>£99.00</p></div>"""
GOOD_SHOP = SHOP.format(title="Relay £9.50", price="<p class=price>£9.50</p>")


@pytest.mark.parametrize(
    ("price", "value", "cause", "text"),
    [
        ("<p class=cost>£9.50</p>", "£9.50", Cause.MOVED, "£9.50"),
        ("<p class=cost>£11.00</p>", "£9.50", Cause.MOVED, "£11.00"),
        ("<p class=cost>11,00 €</p>", 9.5, Cause.MOVED, "11,00 €"),
        ("<div><p class=price>£9.50</p></div>", "£9.50", Cause.MOVED, "£9.50"),
        ("<p class=price>£9.50</p>", "£9.50", Cause.SAME_PLACE, "£9.50"),
        ("<p class=price>£11.00</p>", 9.5, Cause.SAME_PLACE, "£11.00"),
        ("<p class=price>Sold out</p>", "£9.50", Cause.OTHER_TEXT, "Sold out"),
        ("<p class=price></p>", "£9.50", Cause.GONE, None),
        # Not the price of the related product
        ("", "£9.50", Cause.GONE, None),
        ("<script>p = '£9.50'</script>", "£9.50", Cause.IN_CODE, "p = '£9.50'"),
        ("<noscript>£9.50</noscript>", "£9.50", Cause.MOVED, "£9.50"),
    ],
)
def test_the_cause(price: str, value: Any, cause: Cause, text: str | None) -> None:
    good = example(GOOD_SHOP, "price", {"price": value, "name": "Relay"})
    # A title often changes together with the page.
    bad_body = SHOP.format(title="Relay sold out", price=price)
    bad = example(bad_body, "price", {"price": None, "name": "Relay"})

    finding = compare(good, bad, is_same_item=True).finding

    assert finding.cause is cause
    assert (finding.bad_place and finding.bad_place.shown_value) == text


@pytest.mark.parametrize(
    ("field", "value", "old", "new", "cause"),
    [
        ("name", "Relay", "h1 class=name", "h1 class=heading", Cause.MOVED),
        ("title", "Relay", "h1 class=name", "h1 class=heading", Cause.MOVED),
        ("brand", "Acme", "span class=maker", "span class=vendor", Cause.MOVED),
    ],
)
def test_a_value_that_other_places_have_too(
    field: str, value: str, old: str, new: str, cause: Cause
) -> None:
    good_body = GOOD_SHOP.replace("Relay £9.50", "Relay")
    good = example(good_body, field, {field: value})
    bad = example(good_body.replace(old, new), field, {field: None})

    finding = compare(good, bad, is_same_item=True).finding

    assert finding.cause is cause
    assert finding.good_place is not None
    assert finding.bad_place is not None
    assert finding.good_place.path[-1] == old.replace(" class=", ".")
    assert finding.bad_place.path[-1] == new.replace(" class=", ".")


def test_a_number_that_is_everywhere_does_not_mislead() -> None:
    body = "<div class=p><h1>Relay</h1><i class=stock>1</i><b class=q>1</b></div>"
    good = example(body, "stock", {"stock": 1})
    bad = example(body.replace(">1</i>", "></i>"), "stock", {"stock": None})

    assert compare(good, bad, is_same_item=True).finding.cause is Cause.GONE


LIST = "<ul>{}</ul>"
ITEM = "<li class=card><h2>{}</h2><p class=price>{}</p></li>"
ITEMS = [{"name": "A", "price": "£1"}, {"name": "B", "price": "£2"}]


def test_an_item_of_a_list_is_not_mixed_up_with_its_neighbours() -> None:
    a, b = ITEMS
    good_body = LIST.format("".join(ITEM.format(*each.values()) for each in ITEMS))
    good = example(good_body, "price", b, [a])
    bad_item = b | {"price": None}

    for card, cause in (
        ("<li class=card><h2>B</h2></li>", Cause.GONE),
        ("<li class=card><h2>B</h2><p class=cost>£2</p></li>", Cause.MOVED),
        (ITEM.format("B", "Ask us"), Cause.OTHER_TEXT),
    ):
        bad_body = LIST.format(ITEM.format("A", "£1") + card)
        bad = example(bad_body, "price", bad_item, [a])
        assert compare(good, bad, is_same_item=True).finding.cause is cause


def test_a_list_without_an_element_for_each_item() -> None:
    body = "<h2>A</h2><p class=price>£1</p><h2>A</h2><p class=price>£1</p>"
    good = example(body, "price", {"name": "A", "price": "£1"}, [ITEMS[0]])
    bad = example(body, "price", {"name": "A", "price": None}, [ITEMS[0]])

    assert compare(good, bad, is_same_item=True).finding.cause is Cause.UNCLEAR_ITEM


@pytest.mark.parametrize(
    ("bad_body", "cause"),
    [
        ('{"product": {"name": "R", "price": null}}', Cause.GONE),
        ('{"product": {"name": "R", "cost": 5.5}}', Cause.MOVED),
        ('{"error": "too many requests"}', Cause.OTHER_PAGE),
        ("<html>", Cause.OTHER_PAGE),
    ],
)
def test_the_cause_in_json(bad_body: str, cause: Cause) -> None:
    good_body = '{"product": {"name": "R", "price": 5.5}}'
    good = example(good_body, "price", {"price": 5.5}, kind="JsonResponse")
    bad = example(bad_body, "price", {"price": None}, kind="JsonResponse")

    assert compare(good, bad, is_same_item=True).finding.cause is cause


def test_a_page_for_robots() -> None:
    captcha = "<title>Relay £9.50</title><form id=check>" + "<p>Wait</p>" * 500
    good = example(GOOD_SHOP, "price", {"price": "£9.50"})

    result = compare(good, example(captcha, "price", {}), is_same_item=True)

    assert result.finding.cause is Cause.OTHER_PAGE


@pytest.mark.parametrize("value", ["http://[x", "£1,234.50", "nowhere"])
def test_values_that_are_not_in_the_page(value: str) -> None:
    good = example(GOOD_SHOP, "x", {"x": value})

    finding = compare(good, example(GOOD_SHOP, "x", {}), is_same_item=False).finding

    assert finding.cause is Cause.NOT_FOUND


def test_a_small_page_with_a_new_class_is_no_other_page() -> None:
    good = example("<p class=price>£9.50</p>", "price", {"price": "£9.50"})
    bad = example("<p class=cost>£7.00</p>", "price", {})

    assert compare(good, bad, is_same_item=True).finding.cause is Cause.MOVED


def test_a_price_without_its_currency_in_a_script() -> None:
    good = example(GOOD_SHOP, "price", {"price": "£9.50"})
    script = '<script type="application/ld+json">{"price": 9.50}</script>'
    bad = example(SHOP.format(title="Relay", price=script), "price", {})

    assert compare(good, bad, is_same_item=True).finding.cause is Cause.IN_CODE


def test_a_long_text_is_found_by_its_start() -> None:
    text = "Several words that make a sentence. " * 10

    (place,) = find_value(html(f"<p class=about>{text}</p>"), text, "x", "")

    assert place.node.label == "p.about"
    assert find_value(html(f"<p>{'x' * 500}</p>"), "x" * 500, "x", "")


def test_a_cleaned_number() -> None:
    tree = html("<p class=price>£1,234.50</p>")

    assert find_value(tree, "1234.50", "price", "")


def test_a_deeply_nested_page_is_quick() -> None:
    body = "<div><i></i><i></i>" * 200 + "<p class=price>£9.50</p>"
    good = example(f"<main>{body}</main>", "price", {"price": "£9.50"})
    bad = example(f"<nav>{body}</nav>", "price", {})

    start = time.perf_counter()
    compare(good, bad, is_same_item=True)

    assert time.perf_counter() - start < 3


def test_a_heading_is_more_likely_than_a_menu() -> None:
    tree = html("<ul class=breadcrumb><li>Relay</ul><nav>Relay</nav><h1>Relay</h1>")

    first, *_ = find_value(tree, "Relay", "title", "")

    assert first.node.label == "h1"


# Suggestions


def suggestion_for(
    body: str,
    value: str,
    others: Sequence[tuple[str, str | None]] = (),
    field: str = "price",
    good: Sequence[tuple[str, str]] = (),
    kind: str = "HtmlResponse",
) -> Any:
    """The suggestion for a value that is in ``body``, and the same in other pages."""
    bad = example(body, field, {field: None}, kind=kind)
    tree = parse(body, kind)
    assert tree is not None
    place = find_value(tree, value, field, "")[0]

    def numbered(number: int, each: Example) -> Example:
        return replace(each, page=each.page | {"id": number})

    return suggest(
        place,
        numbered(0, bad),
        [
            (numbered(n, example(text, field, {field: None}, kind=kind)), known)
            for n, (text, known) in enumerate(others, start=1)
        ],
        [
            numbered(-n, example(text, field, {field: known}, kind=kind))
            for n, (text, known) in enumerate(good, start=1)
        ],
        is_confirmed=True,
    )


GENERATED = "<div class=product><p class='{}'>£9.50</p></div>"
TABLE = (
    "<table><tr><th>Size</th><td>2</td></tr><tr><th>Price</th><td>£9.50</td></table>"
)


@pytest.mark.parametrize(
    ("body", "text"),
    [
        ("<p class=cost>£9.50</p>", ".cost::text"),
        # Names about the field, and with a meaning, come first.
        ("<p class='big cost price-now'>£9.50</p>", ".price-now::text"),
        ("<p itemprop=price class=x>£9.50</p>", '[itemprop="price"]::text'),
        ("<meta itemprop=price content='£9.50'>", '[itemprop="price"]::attr(content)'),
        # Generated and layout names do not last.
        (GENERATED.format("css-1x9k mt-5"), ".product > p::text"),
        (GENERATED.format("Price_price__x7Kd2"), ".product > p::text"),
        ("<p class=cost>£<b>9</b>.50</p>", ".cost"),
        (
            TABLE,
            '//th[normalize-space()="Price"]/following-sibling::td[1]/text()',
        ),
        (
            "<dl><dt>Price<dd>£9.50</dl>",
            '//dt[normalize-space()="Price"]/following-sibling::dd[1]/text()',
        ),
    ],
)
def test_the_suggested_selector(body: str, text: str) -> None:
    assert suggestion_for(body, "£9.50").query.text == text


@pytest.mark.parametrize(
    ("query", "code"),
    [
        (Query("css", ".cost::text"), 'css(".cost::text").get()'),
        (Query("css", '[a="b"]'), """css('[a="b"]').get()"""),
        (Query("css", ".cost", True), 'css(".cost").xpath("string()").get()'),
        (Query("xpath", """//a[.="it's"]"""), """xpath("//a[.=\\"it's\\"]").get()"""),
    ],
)
def test_the_code_can_be_copied(query: Query, code: str) -> None:
    assert query.code == code
    ast.parse(f"response.{code}")


def test_a_selector_must_find_the_right_value_first() -> None:
    body = "<p class=cost>£1.00</p><div class=product><p class=cost>£9.50</p></div>"

    assert suggestion_for(body, "£9.50").query.text == ".product .cost::text"


def test_the_other_pages_decide_between_selectors() -> None:
    first = "<b class='price-9 amount'>£9.50</b>"
    others = [(f"<b class='price-{n} amount'>£{n}.00</b>", f"£{n}.00") for n in (3, 4)]

    result = suggestion_for(first, "£9.50", others)

    assert result.query.text == ".amount::text"
    assert (result.n_found, result.n_tried, result.n_confirmed) == (3, 3, 3)


def test_no_suggestion_that_only_fits_one_page() -> None:
    others: list[tuple[str, str | None]] = [
        (f"<b class=v{n}>£{n}.00</b>", None) for n in range(4)
    ]

    assert suggestion_for("<b class=cost>£9.50</b>", "£9.50", others) is None


def test_no_suggestion_for_the_wrong_value() -> None:
    # An earlier run knows that these are not the prices.
    others = [
        (f"<b class=cost>£1.00</b><i>£{n}.00</i>", f"£{n}.00") for n in range(5, 8)
    ]

    assert suggestion_for("<b class=cost>£9.50</b>", "£9.50", others) is None


def test_no_suggestion_for_a_text_that_all_pages_have() -> None:
    page = "<b class=label>Buy now</b>"
    others: list[tuple[str, str | None]] = [(page, None)] * 4

    assert suggestion_for(page, "Buy now", others, field="name") is None


def test_pages_with_the_old_form_are_counted() -> None:
    good = [("<p class=price>£1.00</p>", "£1.00"), ("<p class=cost>£2.00</p>", "£2.00")]

    result = suggestion_for("<p class=cost>£9.50</p>", "£9.50", good=good)

    assert (result.n_found_in_good, result.n_good) == (1, 2)


def test_a_suggestion_for_an_item_of_a_list() -> None:
    a, b = ITEMS
    body = LIST.format(
        "<li class=card><h2>A</h2><p class=cost>£1</p></li>"
        "<li class=card><h2>B</h2><p class=cost>£2</p></li>"
    )
    bad = example(body, "price", b | {"price": None}, [a])
    tree = html(body)
    scope = find_scope(tree, bad)
    assert scope is not None
    (place,) = find_value(scope, "£2", "price", "")

    result = suggest(place, bad, [], [], is_confirmed=False)

    assert result is not None
    assert (result.query.text, result.is_in_item) == (".cost::text", True)


def test_a_suggestion_for_json() -> None:
    body = '{"items": [{"cost now": 9.5}], "id": 1}'
    others = [('{"items": [{"cost now": 3.5}]}', "3.5")]

    result = suggestion_for(body, "9.5", others, kind="JsonResponse")

    assert result.query.code == """jmespath('items[0]."cost now"').get()"""
    assert result.n_found == 2


def test_hostile_names_are_not_suggested() -> None:
    body = (
        """<div class='a"b );x md:flex w-1/2' id='x y'><p class=cost>£9.50</p></div>"""
    )

    assert suggestion_for(body, "£9.50").query.text == ".cost::text"
