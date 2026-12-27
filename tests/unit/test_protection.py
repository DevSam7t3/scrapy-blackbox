"""Which runs are kept as examples, for sequences of runs over time."""

from __future__ import annotations

import pytest

from scrapy_blackbox.store.protection import (
    MAX_PERIODS,
    Example,
    FillCounts,
    last_good_examples,
)

BROKEN = [{"price": 0.0}] * 12


def run(
    rates: dict[str, float], items: int = 100, item_class: str = "Item"
) -> tuple[str, FillCounts]:
    filled = {name: round(items * rate) for name, rate in rates.items()}
    return item_class, FillCounts(items, filled)


def protected(*runs: dict[str, float] | tuple[str, FillCounts] | None) -> list[int]:
    """The numbers of the protected runs, from 1. None is a run without good pages."""
    examples = []
    for number, given in enumerate(runs, start=1):
        if given is None:
            examples.append(Example(number, frozenset(), {}))
            continue
        item_class, counts = run(given) if isinstance(given, dict) else given
        kinds = {("parse", item_class): counts}
        examples.append(Example(number, frozenset({"parse"}), kinds))
    found = last_good_examples(examples)
    return sorted(number for number in found if isinstance(number, int))


def test_only_the_newest_of_equal_runs_is_protected() -> None:
    assert protected({"price": 1}, {"price": 1}, {"price": 0.98}) == [3]


def test_runs_without_good_pages_do_not_count() -> None:
    assert protected({"price": 1}, None, None) == [1]


def test_a_silently_broken_run_does_not_take_over() -> None:
    assert protected({"price": 1}, *BROKEN) == [1, 13]


@pytest.mark.parametrize("rate", [0.94, 0.85, 0.81])
def test_a_loss_in_small_steps_is_noticed(rate: float) -> None:
    assert protected({"price": 1}, {"price": rate}, *BROKEN) == [2, 14]


def test_a_repaired_site_ends_the_interruption() -> None:
    assert protected({"price": 1}, *BROKEN, {"price": 1}) == [14]


def test_a_field_that_is_often_empty_says_nothing() -> None:
    assert protected({"price": 0.9}, {"price": 0.1}) == [2]


def test_a_new_field_becomes_normal() -> None:
    assert protected({"name": 1}, {"name": 1, "price": 1}, *BROKEN)[:1] == [2]


@pytest.mark.parametrize("change", ["class", "field"])
def test_an_intended_change_starts_a_new_period(change: str) -> None:
    if change == "class":
        before = run({"price": 1}, item_class="Old")
    else:
        before = run({"price": 1, "removed": 1})
    healthy = [{"price": 1.0}] * 19

    assert protected(before, *healthy, *BROKEN) == [1, 20, 32]


def test_small_runs_do_not_replace_a_large_one() -> None:
    large, small = run({"price": 1}, items=60), run({"price": 1}, items=40)

    assert protected(large, small, small) == [1, 3]
    assert protected(large, small, small, *BROKEN) == [1, 3, 15]


def test_small_runs_replace_each_other() -> None:
    small = run({"price": 1}, items=10)

    assert protected(small, small, small) == [3]
    assert protected(small, run({"price": 0}, items=10)) == [1, 2]


def test_two_kinds_of_runs_that_alternate() -> None:
    products, news = run({"price": 1}), run({"title": 1}, item_class="News")

    assert protected(products, news, products, news) == [3, 4]


def test_a_callback_without_items_keeps_its_newest_run() -> None:
    examples = [Example(n, frozenset({"parse_listing"}), {}) for n in range(5)]

    assert last_good_examples(examples) == {4}


def test_each_callback_has_its_own_examples() -> None:
    examples = [
        Example(1, frozenset({"parse_old"}), {}),
        Example(2, frozenset({"parse"}), {}),
        Example(3, frozenset({"parse"}), {}),
    ]

    assert last_good_examples(examples) == {1, 3}


def test_items_that_always_change_do_not_fill_the_disk() -> None:
    runs = [run({"price": 1}, item_class=f"Item{number}") for number in range(50)]

    assert len(protected(*runs)) == MAX_PERIODS
