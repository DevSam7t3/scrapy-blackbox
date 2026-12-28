from __future__ import annotations

from pathlib import Path

import pytest

from scrapy_blackbox.store.baseline import (
    ACCEPTED_FILE,
    Example,
    learn,
    read_accepted_run,
    write_accepted_run,
)
from scrapy_blackbox.store.protection import FillCounts, ItemKind

KIND = ("parse", "Product")


def counts(price: int, items: int = 100) -> dict[ItemKind, FillCounts]:
    return {KIND: FillCounts(items, {"name": items, "price": price})}


def runs(*prices: int) -> list[Example]:
    return [Example(n, counts(price)) for n, price in enumerate(prices)]


def test_a_field_that_is_nearly_always_filled_is_normal() -> None:
    assert learn(runs(95)).rates == {KIND: {"name": 1.0, "price": 0.95}}
    assert learn(runs(94)).rates == {KIND: {"name": 1.0}}


def test_a_small_run_shows_nothing() -> None:
    assert learn([Example(1, counts(49, items=49))]).rates == {}


@pytest.mark.parametrize(
    ("price", "items", "has_dropped"),
    [(78, 100, True), (79, 100, False), (0, 30, True), (0, 29, False)],
)
def test_a_drop_of_twenty_points_counts(
    price: int, items: int, has_dropped: bool
) -> None:
    drops = learn(runs(98)).find_drops(counts(price, items))

    assert [drop.name for drop in drops] == ["price"] * has_dropped


def test_a_loss_in_small_steps_is_noticed() -> None:
    (drop,) = learn(runs(98, 90, 82)).find_drops(counts(75))

    assert str(drop) == (
        '"price" was filled in 75% of 100 Product items of parse, normally in 98%'
    )


def test_a_field_that_disappears_is_noticed() -> None:
    now = {KIND: FillCounts(100, {"name": 100})}

    assert [drop.rate for drop in learn(runs(100)).find_drops(now)] == [0.0]


def test_the_runs_that_show_the_normal_rates_are_known() -> None:
    assert learn(runs(98, 90, 97, 96)).runs == {0, 3}


def test_a_field_that_was_often_empty_needs_two_good_runs() -> None:
    # The third run crawled some special pages.
    assert learn(runs(40, 40, 100)).rates == {KIND: {"name": 1.0}}
    assert learn(runs(40, 100, 40, 100)).rates == {KIND: {"name": 1.0}}
    assert learn(runs(40, 100, 100)).rates[KIND]["price"] == 1.0


def test_a_warning_about_one_field_does_not_hide_the_others() -> None:
    lost = Example(1, counts(0), frozenset({"parse/Product/price"}))

    baseline = learn([*runs(98), lost])

    assert baseline.rates == {KIND: {"name": 1.0, "price": 0.98}}
    assert baseline.runs == {0, 1}


def test_not_every_run_is_kept_for_a_field_or_class_of_its_own() -> None:
    examples = [
        Example(n, {("parse", f"Item{n}"): FillCounts(100, {f"field{n}": 100})})
        for n in range(200)
    ]
    rare_fields = [
        Example(n, {KIND: FillCounts(100, {"name": 100, f"key{n}": 2})})
        for n in range(200)
    ]

    assert len(learn(examples).runs) == 10
    assert learn(rare_fields).runs == {199}


def test_the_accepted_run_is_remembered(tmp_path: Path) -> None:
    assert read_accepted_run(tmp_path) == ""

    write_accepted_run(tmp_path, "2026")
    write_accepted_run(tmp_path, "2027")

    assert read_accepted_run(tmp_path) == "2027"
    assert [path.name for path in tmp_path.iterdir()] == [ACCEPTED_FILE]


@pytest.mark.parametrize("text", ["", "[]", '{"run": 5}'])
def test_a_damaged_file_is_an_error(tmp_path: Path, text: str) -> None:
    (tmp_path / ACCEPTED_FILE).write_text(text)

    with pytest.raises(ValueError):  # noqa: PT011
        read_accepted_run(tmp_path)
