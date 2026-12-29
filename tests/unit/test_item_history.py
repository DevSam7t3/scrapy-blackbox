"""Which runs of a spider show how many items are normal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from scrapy_blackbox.limits import LimitStep
from scrapy_blackbox.store.accepted import write_accepted
from scrapy_blackbox.store.protection import FillCounts
from scrapy_blackbox.store.runs import (
    FEW_ITEMS,
    MAX_KINDS_TO_PROTECT,
    Run,
    Status,
    _runs_with_normal_counts,
    find_item_history,
)

ALL = "{}"


def run(
    folder: Path,
    number: int,
    items: int,
    *,
    reason: str = "finished",
    is_job: bool = False,
    has_warned: bool = False,
    scraped: int | None = None,
    limit_step: LimitStep = LimitStep.NOTHING,
    spider_args: str = ALL,
) -> Run:
    stats: dict[str, Any] = {
        "item_scraped_count": items if scraped is None else scraped
    }
    if has_warned:
        stats[f"{FEW_ITEMS}Book"] = items
    row = {
        "finish_reason": reason,
        "stats_json": json.dumps(stats),
        "settings_json": json.dumps({"JOBDIR": is_job}),
        "spider_args_json": spider_args,
    }
    return Run(
        folder / f"run-{number}.db",
        Status.FINISHED,
        0,
        row,
        limit_step,
        fill_counts={("parse", "Book"): FillCounts(items)} if items else {},
    )


def normal(runs: list[Run], now: int) -> list[int]:
    """The normal number if ``now`` is suspicious. The oldest run comes first."""
    drops = find_item_history(runs[::-1], ALL).find_drops({"Book": now})
    return [drop.normal for drop in drops]


def test_runs_before_the_accepted_one_are_forgotten(tmp_path: Path) -> None:
    runs = [run(tmp_path, n, 100) for n in range(3)]
    runs += [run(tmp_path, 3, 40, has_warned=True), run(tmp_path, 4, 35)]
    assert normal(runs, 15) == [35]

    write_accepted(tmp_path, "run-3", ALL)

    assert normal(runs, 15) == []


def test_the_accepted_run_counts_even_if_it_is_a_part(tmp_path: Path) -> None:
    runs = [run(tmp_path, 1, 100, is_job=True)]
    assert normal(runs, 0) == []

    write_accepted(tmp_path, "run-1", ALL)

    assert normal(runs, 0) == [100]


def test_runs_that_do_not_have_all_items_say_nothing(tmp_path: Path) -> None:
    good = run(tmp_path, 1, 50, reason="closespider_itemcount")

    for part in (
        run(tmp_path, 2, 3, reason="shutdown"),
        run(tmp_path, 2, 3, is_job=True),
        run(tmp_path, 2, 3, scraped=100),
        run(tmp_path, 2, 3, limit_step=LimitStep.EVERYTHING),
    ):
        assert normal([good, part], 0) == [50]


def test_a_part_does_not_end_the_protection(tmp_path: Path) -> None:
    runs = [
        run(tmp_path, 1, 100),
        run(tmp_path, 2, 0, has_warned=True),
        run(tmp_path, 3, 5, is_job=True),
    ]

    protected = _runs_with_normal_counts(runs[::-1])

    assert protected == {runs[0].path, runs[1].path}
    assert _runs_with_normal_counts([run(tmp_path, 4, 100), *runs[::-1]]) == set()


def test_kinds_of_crawls_that_nobody_uses_any_more(tmp_path: Path) -> None:
    runs = []
    for number in range(100, 100 + MAX_KINDS_TO_PROTECT + 2):
        kind = json.dumps({"category": str(number)})
        runs.append(run(tmp_path, number, 100, spider_args=kind))
        broken = run(tmp_path, 1000 + number, 0, has_warned=True, spider_args=kind)
        runs.append(broken)

    protected = _runs_with_normal_counts(runs[::-1])

    assert protected == {each.path for each in runs[4:]}
