from __future__ import annotations

from pathlib import Path

import pytest

from scrapy_blackbox.store.baseline import (
    ACCEPTED_FILE,
    HealthyRun,
    learn,
    read_accepted_run,
    write_accepted_run,
)
from scrapy_blackbox.store.protection import FillCounts, ItemKind

KIND = ("parse", "Product")


def counts(price: int, items: int = 100) -> dict[ItemKind, FillCounts]:
    return {KIND: FillCounts(items, {"name": items, "price": price})}


def healthy(*prices: int) -> list[HealthyRun]:
    return [HealthyRun(n, counts(price)) for n, price in enumerate(prices)]


def test_a_field_that_is_nearly_always_filled_is_normal() -> None:
    assert learn(healthy(95)).rates == {KIND: {"name": 1.0, "price": 0.95}}
    assert learn(healthy(94)).rates == {KIND: {"name": 1.0}}


def test_a_small_run_shows_nothing() -> None:
    assert learn([HealthyRun(1, counts(49, items=49))]).rates == {}


@pytest.mark.parametrize(
    ("price", "items", "has_dropped"),
    [(78, 100, True), (79, 100, False), (0, 10, True), (0, 9, False)],
)
def test_a_drop_of_twenty_points_counts(
    price: int, items: int, has_dropped: bool
) -> None:
    drops = learn(healthy(98)).find_drops(counts(price, items))

    assert [drop.name for drop in drops] == ["price"] * has_dropped


def test_a_loss_in_small_steps_is_noticed() -> None:
    (drop,) = learn(healthy(98, 90, 82)).find_drops(counts(75))

    assert str(drop) == (
        '"price" was filled in 75% of 100 Product items of parse, normally in 98%'
    )


def test_a_field_that_disappears_is_noticed() -> None:
    now = {KIND: FillCounts(100, {"name": 100})}

    assert [drop.rate for drop in learn(healthy(100)).find_drops(now)] == [0.0]


def test_the_runs_that_show_the_normal_rates_are_known() -> None:
    assert learn(healthy(98, 90, 97, 96)).runs == {0, 3}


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
