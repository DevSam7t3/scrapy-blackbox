from __future__ import annotations

import pytest

from scrapy_blackbox.store.item_counts import CountedRun, ItemHistory


def history(*numbers: int, few: frozenset[str] = frozenset()) -> ItemHistory:
    return ItemHistory(CountedRun(n, {"Book": i}, few) for n, i in enumerate(numbers))


@pytest.mark.parametrize(
    ("earlier", "now", "is_reported"),
    [
        # Nothing at all needs only one run.
        ([10], 0, True),
        ([9], 0, False),
        ([500, 9], 0, False),
        ([], 0, False),
        # A smaller number needs three.
        ([100, 100], 1, False),
        ([100, 100, 100], 49, True),
        ([100, 100, 100], 50, False),
        ([100, 100, 29], 1, False),
        # The smallest one counts, and only of the newest runs.
        ([900, 100, 900], 60, False),
        ([5] + [100] * 10, 40, True),
        ([5] + [100] * 9, 40, False),
    ],
)
def test_far_fewer_items(earlier: list[int], now: int, is_reported: bool) -> None:
    drops = history(*earlier).find_drops({"Book": now})

    assert bool(drops) == is_reported


def test_the_text_of_the_warning() -> None:
    known = history(120, 100, 110)

    assert [str(drop) for drop in known.find_drops({})] == [
        "The crawl yielded no Book items, and earlier ones at least 100"
    ]
    assert [str(drop) for drop in known.find_drops({"Book": 3})] == [
        "The crawl yielded only 3 Book items, and earlier ones at least 100"
    ]


def test_a_run_that_warned_shows_nothing() -> None:
    runs = [
        CountedRun(1, {"Book": 100, "Review": 50}),
        CountedRun(2, {"Review": 50}, few=frozenset({"Book"})),
    ]

    drops = ItemHistory(runs).find_drops({})

    assert [(drop.item_class, drop.normal) for drop in drops] == [
        ("Book", 100),
        ("Review", 50),
    ]


def test_a_new_class_says_nothing_about_older_runs() -> None:
    runs = [CountedRun(1, {"Book": 100}), CountedRun(2, {"Book": 90, "Review": 40})]

    drops = ItemHistory(runs).find_drops({"Book": 95})

    assert [drop.item_class for drop in drops] == ["Review"]


def test_the_runs_to_keep() -> None:
    assert history(1, 2, 3, 4).newest_runs("Book") == {1, 2, 3}
    assert history(1).newest_runs("Other") == set()
