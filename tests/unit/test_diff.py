from __future__ import annotations

from typing import Any

import pytest

from scrapy_blackbox.codec import TYPE, VALUE
from scrapy_blackbox.diff.outline import compare_around
from scrapy_blackbox.diff.search import Place, find_similar, find_value, spellings
from scrapy_blackbox.diff.tree import Node, parse, title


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


def test_similar_values_have_the_same_form() -> None:
    tree = html("<p>£9.50</p><p>£9</p><p>9.50</p><p>was £9.50</p>")

    assert [place.shown_value for place in find_similar(tree, "£45.17", "x")] == [
        "£9.50"
    ]
    # A number alone is everywhere.
    assert find_similar(tree, 45.17, "x") == []


def test_a_renamed_class() -> None:
    good = html("<div class=a><h1></h1><p class=price>5 EUR</p></div><footer/>")
    bad = html("<div class=a><h1></h1><p class=cost>5 EUR</p></div><nav/>")
    (good_place,) = find_value(good, "5 EUR", "price", "")
    (bad_place,) = find_value(bad, "5 EUR", "price", "")

    surroundings, lines = compare_around(good_place.node, bad, bad_place.node)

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
    surroundings, lines = compare_around(good_place.node, bad, bad_place.node)

    assert surroundings == ["html", "body"]
    assert ("-", "  main") in [(line.sign, line.text) for line in lines]


def test_the_same_structure_has_no_differences() -> None:
    good, bad = html("<p class=a>1 EUR</p>"), html("<p class=a>2 EUR</p>")
    (place,) = find_value(good, "1 EUR", "x", "")

    assert compare_around(place.node, bad)[1] == []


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
