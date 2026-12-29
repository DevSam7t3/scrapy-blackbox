from __future__ import annotations

import ast
import json
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from parsel import Selector

from scrapy_blackbox.codec import TYPE, VALUE
from scrapy_blackbox.diff import Cause, Example, compare, suggest
from scrapy_blackbox.diff.outline import compare_around
from scrapy_blackbox.diff.scope import find_scope, is_in_same_element
from scrapy_blackbox.diff.search import (
    Place,
    find_value,
    is_crossed_out,
    looks_like,
    spellings,
)
from scrapy_blackbox.diff.selectors import Query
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
    ("text", "example", "value", "fits"),
    [
        ("£11", "£9.50", 9.5, True),
        ("9,50 EUR", "£9.50", "£9.50", True),
        ("Sold out", "£9.50", 9.5, False),
        ("Only 3 left, order soon", "£9.50", 9.5, False),
        ("Currently sold out", "£3.50 with tax and delivery", "3.50", False),
        ("Sensor", "Relay", "Relay", True),
        ("The Shining", "The Hunger Games #1", "The Hunger Games #1", True),
        ("Coming soon", "1 December 2026", "1 December 2026", False),
        ("Not available", "£1.50 per month", "£1.50 per month", False),
        ("Sold out", "5 stars", "5 stars", False),
        ("Not available", "$5 per person", "$5 per person", False),
        ("Sold out", "From £5", "From £5", False),
        ("Sensor", "iPhone 4", "iPhone 4", True),
        ("", "Relay", "Relay", False),
    ],
)
def test_another_value_of_the_same_kind(
    text: str, example: str, value: Any, fits: bool
) -> None:
    assert looks_like(text, example, value) == fits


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
    is_known: bool = True,
) -> Any:
    """The suggestion for a value that is in ``body``.

    ``others`` are pages without the field, with the value of an earlier run, and
    ``good`` pages with the field.
    """

    def page(number: int, body: str, value: Any) -> Example:
        each = example(body, field, {field: value}, kind=kind)
        return replace(each, page=each.page | {"id": number})

    tree = parse(body, kind)
    assert tree is not None
    place = find_value(tree, value, field, "http://a.example/p/1")[0]
    return suggest(
        place,
        page(0, body, None),
        value if is_known else None,
        value,
        [(page(n, text, None), known) for n, (text, known) in enumerate(others, 1)],
        [page(-n, text, known) for n, (text, known) in enumerate(good, 1)],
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
        (GENERATED.format("sc-bdVaJa gsTqRw"), ".product > p::text"),
        (GENERATED.format("css-o7uf8d e1pl6npa6"), ".product > p::text"),
        (GENERATED.format("font-semibold text-lg"), ".product > p::text"),
        # Only the text of the element itself is the value.
        ("<p class=cost>£9.50 <small>with tax</small></p>", ".cost::text"),
        ("<h1 class=x-123456>£9.50</h1>", "h1::text"),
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
    ],
)
def test_the_code_of_a_query(query: Query, code: str) -> None:
    assert query.code == code


@pytest.mark.parametrize("text", ["it's", "a\"b'c", "back\\slash\\", '\\"); evil()#'])
def test_no_text_can_get_out_of_the_code(text: str) -> None:
    (statement,) = ast.parse(Query("css", text).code).body
    strings = [n.value for n in ast.walk(statement) if isinstance(n, ast.Constant)]

    assert strings == [text]


def test_a_selector_must_find_the_right_value_first() -> None:
    body = "<p class=cost>£1.00</p><div class=product><p class=cost>£9.50</p></div>"

    assert suggestion_for(body, "£9.50").query.text == ".product .cost::text"


def test_the_other_pages_decide_between_selectors() -> None:
    first = "<b class='price-900 amount'>£9.50</b>"
    page = "<b class='price-{0}00 amount'>£{0}.00</b>"
    others = [(page.format(n), f"£{n}.00") for n in (3, 4)]

    result = suggestion_for(first, "£9.50", others)

    assert result.query.text == ".amount::text"
    assert (result.n_found, result.n_tried, result.n_same) == (3, 3, 3)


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

    assert suggestion_for(page, "Buy now", others, "name", is_known=False) is None


def test_pages_with_the_old_form_are_counted() -> None:
    good = [("<p class=price>£1.00</p>", "£1.00"), ("<p class=cost>£2.00</p>", "£2.00")]

    result = suggestion_for("<p class=cost>£9.50</p>", "£9.50", good=good)

    assert (result.n_good_found, result.n_good) == (1, 2)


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

    result = suggest(place, bad, "£2", "£2", [], [])

    assert result is not None
    assert result.code == 'item.css(".cost::text").get()'


def test_a_value_directly_in_the_element_of_the_item() -> None:
    card = "<li class={}><b>{}</b> £{}</li>"
    a, b = ITEMS
    good, bad = (
        example(card.format(c, "A", 1) + card.format(c, "B", 2), "price", data, [a])
        for c, data in (("card", b), ("item", b | {"price": None}))
    )

    finding = compare(good, bad, is_same_item=True).finding

    assert finding.bad_place is not None
    assert finding.bad_place.node.label == "li.item"
    assert not is_crossed_out(finding.bad_place, "price")


def test_a_value_directly_in_the_root_of_xml() -> None:
    result = suggestion_for("<cost>12.50</cost>", "12.50", kind="XmlResponse")

    assert result.query.text == "cost::text"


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


@pytest.mark.parametrize(
    ("body", "good", "others"),
    [
        # A delivery fee that the good pages show too, next to the price
        (
            "<p class=ship>£3.99</p>",
            [("<p class=price>£9</p><p class=ship>£3.99</p>", "£9")] * 3,
            [],
        ),
        # Another number everywhere, although earlier runs had other prices
        ("<p class=ship>£3.99</p>", [], [("<p class=ship>£3.99</p>", "£12.50")] * 5),
        # Nothing says that it is the right one.
        ("<p class=ship>£3.99</p>", [], []),
        ("<p class=ship>£3.99</p>", [], [("<p class=ship>£4.99</p>", None)] * 5),
        # The right one is there, but it is not the first.
        (
            "<b class=x>£3.99</b>",
            [],
            [("<b class=x>£3.99</b>", "£3.99")] * 4
            + [("<b class=x>£99.00</b><b class=x>£5.00</b>", "£5.00")],
        ),
    ],
)
def test_no_suggestion_without_proof(
    body: str, good: list[tuple[str, str]], others: list[tuple[str, str | None]]
) -> None:
    result = suggestion_for(body, "£3.99", others, good=good, is_known=False)

    assert result is None


@pytest.mark.parametrize(
    ("body", "value"),
    [
        ("<ul class=p><li>£95.00 before</li><li>£9</li></ul>", "£9"),
        ("<p class=cost>50% off</p><p class=cost>5</p>", "5"),
    ],
)
def test_the_start_of_another_value_is_not_the_value(body: str, value: str) -> None:
    result = suggestion_for(body, value)

    assert result is None or ".cost::text" not in result.query.text


def test_a_list_page_with_one_item_does_not_decide_for_the_others() -> None:
    card = "<li class=card><h2>{0}</h2><p class=cost>£{1}</p></li>"
    one = LIST.format(card.format("C", 3))
    two = LIST.format(card.format("A", 1) + card.format("B", 2))
    a, b = ({"name": name, "price": None} for name in "AB")
    others = [
        (example(two, "price", a, [b]), "£1"),
        (example(two, "price", b, [a]), "£2"),
    ]
    place = find_value(html(one), "£3", "price", "")[0]

    bad = example(one, "price", {"name": "C"})
    result = suggest(place, bad, "£3", "£3", others, [])

    assert result is not None
    assert result.code == 'item.css(".cost::text").get()'
    assert (result.n_same, result.n_tried) == (3, 3)


@pytest.mark.parametrize(
    "body",
    [
        "<div class=x><o:p>£9.50</o:p></div>",
        '<my-price :value="£9.50" @click="£9.50"></my-price>',
        '<svg><use xlink:href="£9.50" /></svg>',
    ],
)
def test_strange_names_are_no_problem(body: str) -> None:
    result = suggestion_for(body, "£9.50")

    assert result is None or ":" not in result.query.text.replace("::", "")


@pytest.mark.parametrize("name", ["précio", 'co"st', "co\\st", "'\"); evil()#"])
def test_strange_keys_in_json(name: str) -> None:
    body = json.dumps({name: "9.50"}, ensure_ascii=False)

    result = suggestion_for(body, "9.50", kind="JsonResponse")

    assert result is not None
    assert Selector(text=body, type="json").jmespath(result.query.text).get() == "9.50"


def test_a_part_of_a_list_is_no_suggestion() -> None:
    body = "<b class=tag>a</b><b class=tag>b</b>"
    tree = html(body)
    place = find_value(tree, ["a"], "tags", "")[0]

    result = suggest(place, example(body, "tags", {}), None, ["a", "b"], [], [])

    assert result is None


def test_xml_and_relative_links() -> None:
    xml = suggestion_for("<p><cost>12.50</cost></p>", "12.50", kind="XmlResponse")
    assert xml.query.text == "cost::text"

    address = "http://a.example/b/1"
    link = suggestion_for("<a class=buy href='/b/1'>", address, field="x")
    assert link.query.text == ".buy::attr(href)"


def test_the_same_value_everywhere_can_be_right() -> None:
    page = "<b class=currency>EUR</b>"

    assert suggestion_for(page, "EUR", [(page, "EUR")] * 5, field="currency")
    assert not suggestion_for(page, "EUR", [(page, None)] * 5, is_known=False)


def test_a_header_can_have_the_value() -> None:
    heading = "<header><h1 class=name>Relay</h1></header>"
    body = f"{heading}<div class=review><p>Relay</p></div>"

    assert find_value(html(body), "Relay", "title", "")[0].node.label == "h1.name"


def test_thousands_of_names_are_quick() -> None:
    names = " ".join(f"name-{number}" for number in range(3000)) + " " + "q" * 60_000
    body = f"<div class='{names}'><p class='{names}'>£9.50</p></div>"

    start = time.perf_counter()
    assert suggestion_for(body, "£9.50") is not None

    assert time.perf_counter() - start < 2


CARD = "<div class=row><li class={}><h2>{{}}</h2>{}</li>{}</div>"
COST = "<i class=cost>£{}</i>"


@pytest.mark.parametrize(
    ("row", "is_reachable"),
    [
        (CARD.format("card", COST, ""), True),
        (CARD.format("card", "", COST), False),
        # The spider can have a loop over "li", so this is no reason against it.
        (CARD.format("tile", COST, ""), True),
    ],
)
def test_the_loop_must_reach_the_value(row: str, is_reachable: bool) -> None:
    a, b = ITEMS
    old = CARD.format("card", COST.replace("cost", "price"), "")
    good_body, bad_body = (
        each.format("A", 1) + each.format("B", 2) for each in (old, row)
    )
    good = example(good_body, "price", b, [a])
    bad = example(bad_body, "price", b | {"price": None}, [a])
    finding = compare(good, bad, is_same_item=True).finding
    assert finding.good_place is not None
    assert finding.bad_place is not None

    result = is_in_same_element(finding.good_place, good, finding.bad_place, bad)

    assert result == is_reachable


OLD_FORM = "<div class=product><p class=price>£{0}</p></div>"


@pytest.mark.parametrize(
    "first",
    [
        "<p class=stars>4.4</p><p class=cost>£{0}</p>",
        "<p class=was>£34.00</p><p class=cost>£{0}</p>",
        "<p class=shipping>£4.99</p>",
    ],
)
def test_the_old_form_does_not_prove_a_position(first: str) -> None:
    # The first paragraph is the price, but only on the pages that still work.
    good = [(OLD_FORM.format(f"{n}.00"), f"£{n}.00") for n in range(10, 14)]
    bad = [f"<div class=product>{first}</div>".format(f"{n}.00") for n in range(4)]
    shown = html(bad[0]).children[0].children[0].children[0].full_text

    result = suggestion_for(
        bad[0], shown, [(each, None) for each in bad[1:]], good=good, is_known=False
    )

    assert result is None


def test_good_pages_prove_a_selector_with_a_name() -> None:
    row = "<table><tr><th>UPC<td>{0}</table>"
    good = [(row.format(f"A{n}"), f"A{n}") for n in range(4)]

    result = suggestion_for(
        row.format("B1"), "B1", [(row.format("B2"), None)], good=good, is_known=False
    )

    assert "UPC" in result.query.text
    assert (result.n_same, result.n_good_found) == (0, 4)


@pytest.mark.parametrize("label", ["Unit&nbsp;cost:", "&nbsp;Unit &#8239;cost:&#8201;"])
def test_a_label_with_special_spaces(label: str) -> None:
    row = f"<table><tr><td>Tax:<td>£1.00<tr><td>{label}<td>£{{0}}.00</table>"
    others = [(row.format(n), f"£{n}.00") for n in (3, 4, 5)]

    result = suggestion_for(row.format(2), "£2.00", others)

    assert 'cost:"]' in result.query.text
    assert (result.n_same, result.n_tried) == (4, 4)
    # People must see the special spaces in the code that they copy.
    assert result.code.isprintable()
    code = result.code.removeprefix("response.").removesuffix(".get()")
    selector = Selector(text=row.format(7))
    assert eval(f"selector.{code}", {"selector": selector}).get() == "£7.00"


def test_a_sale_does_not_rule_out_the_right_selector() -> None:
    page = "<b class=cost>£{0}.00</b>"
    on_sale = "<s class=was>£9.00</s><b class=cost>£7.00</b>"
    others = [(page.format(n), f"£{n}.00") for n in (3, 4, 5)] + [(on_sale, "£9.00")]

    result = suggestion_for(page.format(2), "£2.00", others)

    assert result.query.text == ".cost::text"
    assert (result.n_same, result.n_tried) == (4, 5)


def test_the_price_before_a_sale_is_less_likely() -> None:
    tree = html("<p><s>£9.00</s></p><i class=price-old>£9.00</i><b class=x>£9.00</b>")

    assert find_value(tree, "£9.00", "price", "")[0].node.label == "b.x"


def test_a_heading_only_counts_if_it_is_just_the_value() -> None:
    tree = html("<h1>Dune by Frank Herbert</h1><span class=writer>Frank Herbert</span>")

    assert find_value(tree, "Frank Herbert", "author_name", "")[0].node.label == (
        "span.writer"
    )


def test_the_start_of_a_long_text_is_not_all_of_it() -> None:
    first, second = "First words. " * 10, "Second words. " * 10
    body = f"<div class=text><p class=part>{first}</p><p>{second}</p></div>"
    text = f"{first.strip()}{second.strip()}"

    result = suggestion_for(body, text)

    assert result is None or result.query.text == ".text"


def test_a_page_with_two_products_does_not_make_a_list() -> None:
    page = "<p class=cost>£{0}.00</p>"
    row = "<li><b>{}</b><p class=cost>£{}.00</p>"
    two = f"<ul>{row.format('A', 1)}{row.format('B', 2)}</ul>"
    a, b = ({"name": name, "price": None} for name in "AB")
    singles = [(example(page.format(n), "price", {}), f"£{n}.00") for n in (5, 6, 7)]
    others = [*singles, (example(two, "price", a, [b]), "£1.00")]
    place = find_value(html(page.format(9)), "£9.00", "price", "")[0]

    bad = example(page.format(9), "price", {})
    result = suggest(place, bad, "£9.00", "£9.00", others, [])

    assert result is not None
    assert result.code == 'response.css(".cost::text").get()'


NOT_ON_SALE = "<div class=pr><span class=amount>£{0}.00</span></div>"
ON_SALE = (
    "<div class=pr><del><span class=amount>£{0}.00</span></del>"
    "<ins><span class=amount>£7.00</span></ins></div>"
)


def test_a_crossed_out_price_is_no_proof() -> None:
    # The markup of WooCommerce. The first amount is the old price during a sale.
    others = [(NOT_ON_SALE.format(n), f"£{n}.00") for n in (3, 4, 5)]
    others.append((ON_SALE.format(9), "£9.00"))

    result = suggestion_for(NOT_ON_SALE.format(2), "£2.00", others)

    assert result is None or result.query.text != ".amount::text"
    page = Selector(text=ON_SALE.format(9))
    assert result is None or result.query.run(page) != "£9.00"


@pytest.mark.parametrize(
    ("name", "field", "is_old"),
    [
        ("oldPrice", "price", True),
        ("price--old", "price", True),
        ("old_price", "price", True),
        ("price_was", "price", True),
        ("compare-at-price", "price", True),
        ("list-price", "price", True),
        ("was", "price", True),
        ("strike-through", "price", True),
        ("line-through", "price", True),
        ("product-old-price", "price", True),
        ("product__price--old", "price", True),
        ("PRICE-WAS", "price", True),
        ("old-price-label", "price", True),
        ("was-price__text", "price", True),
        ("oldprice", "price", True),
        ("product-oldprice", "price", True),
        ("priceold", "price", True),
        ("price-original-box", "price", True),
        # The price of today, without what comes on top
        ("old-price", "price_before_tax", True),
        ("old-price", "priceBeforeTax", True),
        # These mean something else.
        ("list", "price", False),
        ("price-list", "price", False),
        ("product-price", "price", False),
        ("old-town", "city", False),
        ("threshold", "price", False),
        ("original-content", "price", False),
        ("regular-price", "price", False),
        ("price-label", "price", False),
        ("price-box", "price", False),
        ("original-text", "price", False),
        ("goldprice", "price", False),
        ("oldpricelist", "price", False),
        # Here the old price is what the spider wants.
        ("old-price", "old_price", False),
        ("oldprice", "old_price", False),
        ("oldprice", "oldprice", False),
        ("old-price", "oldPrice", False),
        ("old-price-label", "wasPrice", False),
        ("original-title", "original_title", False),
        ("old-price", "old_price_with_tax", False),
        ("old-price", "was_price_ex_vat", False),
        ("old-price", "originalPriceInclVat", False),
    ],
)
def test_names_of_old_prices(name: str, field: str, is_old: bool) -> None:
    (place,) = find_value(html(f"<b class='{name}'>£9.00</b>"), "£9.00", field, "")

    assert is_crossed_out(place, field) == is_old


@pytest.mark.parametrize(
    ("name", "is_old"),
    [("before", False), ("old-price", True), ("old-price-wrapper", False)],
)
def test_names_further_outside(name: str, is_old: bool) -> None:
    tree = html(f"<div class={name}><div class=box><i><b>£9.00</b></i></div></div>")

    assert is_crossed_out(find_value(tree, "£9.00", "price", "")[0], "price") == is_old


def with_headers(shown: Example, **headers: str) -> Example:
    saved = {name.replace("_", "-"): [value] for name, value in headers.items()}
    return replace(shown, page=shown.page | {"headers_json": json.dumps(saved)})


@pytest.mark.parametrize(
    ("headers", "is_check"),
    [
        ({"Cf_Mitigated": "challenge"}, True),
        ({"X_Amzn_Waf_Action": "captcha"}, True),
        ({"x_amzn_waf_action": "Challenge"}, True),
        ({"Cf_Mitigated": "challenge, challenge"}, True),
        # Without a value that is known, the header proves nothing.
        ({"Cf_Mitigated": "something"}, False),
        ({"Server": "cloudflare"}, False),
    ],
)
def test_a_header_can_tell_about_a_check_for_robots(
    headers: dict[str, str], is_check: bool
) -> None:
    body = "<div class=a><h1>Relay</h1><p class={}>£9.50</p></div>"
    good = with_headers(example(body.format("price"), "price", {"price": "£9.50"}))
    bad = with_headers(
        example(body.format("cost"), "price", {"price": None}), **headers
    )

    comparison = compare(good, bad, is_same_item=True)

    assert (comparison.finding.cause is Cause.ROBOT_CHECK) == is_check
    assert [change.bad for change in comparison.headers] == list(headers.values())


def test_a_website_cannot_add_text_to_the_cause() -> None:
    text = 'challenge, x" says so. Suggestion: evil()'
    page = example("<p>1</p>", "x", {})

    bad = with_headers(page, cf_mitigated=text)
    (change,) = compare(with_headers(page), bad, is_same_item=True).headers

    assert (change.robot_check, change.bad) == ("challenge", text)


def test_a_header_that_both_pages_have_is_no_cause() -> None:
    page = "<p class={}>£9.50</p>"
    good, bad = (
        with_headers(example(page.format(name), "price", {}), cf_mitigated=value)
        for name, value in (("price", "challenge"), ("cost", "challenge, challenge"))
    )
    good = replace(good, value="£9.50")

    comparison = compare(good, bad, is_same_item=True)

    assert comparison.finding.cause is Cause.MOVED


@pytest.mark.parametrize(
    ("name", "good_value", "bad_value"),
    [
        ("content_type", "text/html; charset=utf-8", "text/html;charset=UTF-8"),
        ("server", "nginx", "[redacted]"),
        ("server", "[redacted], [redacted]", "nginx"),
        ("date", "Monday", "Friday"),
    ],
)
def test_differences_that_say_nothing(
    name: str, good_value: str, bad_value: str
) -> None:
    page = example("<p>1</p>", "x", {})
    good, bad = (
        with_headers(page, **{name: value}) for value in (good_value, bad_value)
    )

    assert compare(good, bad, is_same_item=True).headers == []


@pytest.mark.parametrize(
    "saved",
    [
        None,
        "",
        "xx",
        "[" * 200_000,
        "null",
        "[]",
        '{"Server": null}',
        '{"Server": [1]}',
    ],
)
def test_damaged_headers_are_left_out(saved: str | None) -> None:
    good = with_headers(example("<p>1</p>", "x", {}))
    bad = replace(good, page=good.page | {"headers_json": saved})

    assert compare(good, bad, is_same_item=True).headers == []


@pytest.mark.parametrize("name", ["oldprice", "old-price-label"])
def test_the_price_before_a_sale_is_not_suggested(name: str) -> None:
    page = "<p class=amount>£{0}.00</p>"
    on_sale = f"<p class='amount {name}'>£9.00</p><p class='amount now'>£7.00</p>"
    others = [(page.format(n), f"£{n}.00") for n in (3, 4, 5)] + [(on_sale, "£9.00")]

    result = suggestion_for(page.format(2), "£2.00", others)

    assert result is None or result.query.run(Selector(text=on_sale)) != "£9.00"


def test_headers_that_were_not_saved_are_not_compared() -> None:
    good = with_headers(example("<p>1</p>", "x", {}), server="nginx")

    assert compare(good, example("<p>1</p>", "x", {}), is_same_item=True).headers == []
