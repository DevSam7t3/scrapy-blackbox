from __future__ import annotations

import pytest

from scrapy_blackbox.store.item_counts import (
    CountedRun,
    ItemHistory,
    are_all_counted,
    count_items,
    kind_of_crawl,
)
from scrapy_blackbox.store.protection import FillCounts


def history(*numbers: int, few: frozenset[str] = frozenset()) -> ItemHistory:
    return ItemHistory(CountedRun(n, {"Book": i}, few) for n, i in enumerate(numbers))


@pytest.mark.parametrize(
    ("earlier", "now", "is_reported"),
    [
        # Nothing at all needs only one run.
        ([10], 0, True),
        ([9], 0, False),
        ([500, 9], 0, False),
        # The recorder of an older version did not warn about these.
        ([100, 0, 0], 0, True),
        ([], 0, False),
        # A smaller number needs three.
        ([100, 100], 1, False),
        ([100, 100, 100], 49, True),
        ([100, 100, 100], 50, False),
        ([100, 100, 29], 1, False),
        ([30, 30, 30], 14, True),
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
        "The crawl yielded no Book items, normally at least 100"
    ]
    assert [str(drop) for drop in known.find_drops({"Book": 3})] == [
        "The crawl yielded only 3 Book items, normally at least 100"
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


def test_stopped_runs_only_count_if_there_are_no_others() -> None:
    stopped = [CountedRun(n, {"Book": 50}, is_complete=False) for n in range(3)]
    broken = CountedRun(3, {}, few=frozenset({"Book"}))

    assert ItemHistory([*stopped, broken]).find_drops({"Book": 20})
    # The complete one shows what is normal.
    whole = CountedRun(4, {"Book": 200})
    assert ItemHistory([*stopped, whole]).find_drops({})[0].normal == 200


def test_the_accepted_run_is_normal_whatever_it_has() -> None:
    accepted = CountedRun(1, {"Book": 0}, few=frozenset({"Book"}), is_accepted=True)

    assert not ItemHistory([accepted, CountedRun(2, {"Book": 100})]).find_drops({})


def test_the_items_of_all_callbacks_are_added_up() -> None:
    counts = {("a", "Book"): FillCounts(3), ("b", "Book"): FillCounts(4)}

    assert count_items(counts) == {"Book": 7}
    assert are_all_counted({"item_scraped_count": 7}, counts)
    assert are_all_counted({}, {})
    assert not are_all_counted({"item_scraped_count": 8}, counts)
    assert not are_all_counted({"item_scraped_count": "x"}, counts)


def test_dropped_items_were_yielded_too() -> None:
    counts = {("a", "Book"): FillCounts(83)}
    stats = {"item_scraped_count": 5, "item_dropped_count": 395}

    assert not are_all_counted(stats, counts)


def test_the_accepted_run_counts_although_it_looks_broken() -> None:
    runs = [CountedRun(1, {"Book": 100}), CountedRun(2, {}, is_accepted=True)]

    assert not ItemHistory(runs).find_drops({})


@pytest.mark.parametrize(
    ("spider_args", "kind"),
    [
        ({"x": "1", "_job": "a1", "b": "2"}, '{"b": "2", "x": "1"}'),
        ({}, "{}"),
        (None, "null"),
        ([1], "null"),
    ],
)
def test_the_kind_of_a_crawl(spider_args: object, kind: str) -> None:
    assert kind_of_crawl(spider_args) == kind
