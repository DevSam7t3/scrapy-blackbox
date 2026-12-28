"""Learns how often each field is normally filled, from earlier runs.

The best rate counts, and not the one of the previous run. Otherwise a field that is
lost in small steps would never be noticed. But a field that was often empty is only
watched after two good runs. One of them can be a crawl of some special pages.
"""

from __future__ import annotations

import json
from collections.abc import Hashable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.store.protection import (
    ENOUGH_ITEMS,
    NORMAL_FILL_RATE,
    FillCounts,
    ItemKind,
    is_suspicious_drop,
)

# With fewer items than this, some empty fields can be a coincidence.
MIN_ITEMS_TO_WARN = 30

# An item class or callback that was not seen in so many runs is forgotten, and no
# more runs than this are kept to show what is normal.
MAX_RUNS_TO_REMEMBER = 10

# Lies next to the recordings, so that nothing in them has to change.
ACCEPTED_FILE = "accepted-run.json"


@dataclass(frozen=True, slots=True)
class Example:
    """A run that ended normally, as far as it matters here."""

    run: Hashable
    fill_counts: dict[ItemKind, FillCounts]
    # The fields that it warned about, as ``drop_name`` writes them. They were lost
    # in this run, so it does not show how they normally are.
    lost: frozenset[str] = frozenset()


def describe_drop(name: str, percent: int) -> str:
    """Tell people about a lost field that a recording names."""
    callback, item_class, field_name = split_drop_name(name)
    return (
        f'"{field_name}" was filled in only {percent}% of the {item_class} items of '
        f"{callback}. In earlier runs nearly all had it."
    )


def split_drop_name(name: str) -> tuple[str, str, str]:
    """The callback, the item class and the field. Only the field can have a "/"."""
    callback, item_class, field_name = [*name.split("/", 2), "", ""][:3]
    return callback, item_class, field_name


def drop_name(callback: str, item_class: str, name: str) -> str:
    return f"{callback_text(callback)}/{item_class}/{name}"


@dataclass(frozen=True, slots=True)
class FieldDrop:
    """A field that is filled much less often than normally."""

    callback: str
    item_class: str
    name: str
    items: int
    rate: float
    normal_rate: float

    def __str__(self) -> str:
        return (
            f'"{self.name}" was filled in {self.rate:.0%} of {self.items} '
            f"{self.item_class} items of {self.callback}, normally in "
            f"{self.normal_rate:.0%}"
        )


@dataclass(frozen=True, slots=True)
class Baseline:
    """The normal fill rates, and the runs that show them."""

    rates: dict[ItemKind, dict[str, float]] = field(default_factory=dict)
    runs: frozenset[Hashable] = frozenset()

    def normal_fields(self, callback: str, item_class: str) -> dict[str, float]:
        return self.rates.get((callback, item_class), {})

    def find_drops(self, counts: dict[ItemKind, FillCounts]) -> list[FieldDrop]:
        return [
            FieldDrop(
                callback_text(callback),
                item_class,
                name,
                count.items,
                count.rate(name),
                normal,
            )
            for (callback, item_class), count in sorted(counts.items())
            if count.items >= MIN_ITEMS_TO_WARN
            for name, normal in sorted(self.normal_fields(callback, item_class).items())
            if is_suspicious_drop(normal, count.rate(name))
        ]


class _FieldHistory:
    """The fill rates of one field, from the oldest run to the newest."""

    def __init__(self, *, is_new_kind: bool) -> None:
        # Nothing speaks against the first run of a kind of items.
        self._runs_needed = 1 if is_new_kind else 2
        self._good_runs_in_a_row = 0
        self.is_normally_filled = False
        self.best_rate = 0.0
        self.best_run: Hashable = None

    def add(self, run: Hashable, rate: float) -> None:
        if rate < NORMAL_FILL_RATE:
            self._good_runs_in_a_row = 0
            self._runs_needed = 2
            return
        self._good_runs_in_a_row += 1
        if self._good_runs_in_a_row >= self._runs_needed:
            self.is_normally_filled = True
        if rate >= self.best_rate:
            self.best_rate, self.best_run = rate, run


def learn(oldest_first: Iterable[Example]) -> Baseline:
    """Find the fields that are normally filled in nearly all items."""
    examples = list(oldest_first)
    histories: dict[ItemKind, dict[str, _FieldHistory]] = {}
    for example in examples:
        for kind, count in example.fill_counts.items():
            if count.items < ENOUGH_ITEMS:
                continue
            is_new_kind = kind not in histories
            fields = histories.setdefault(kind, {})
            for name in {*fields, *count.filled}:
                if drop_name(*kind, name) in example.lost:
                    continue
                if name not in fields:
                    fields[name] = _FieldHistory(is_new_kind=is_new_kind)
                fields[name].add(example.run, count.rate(name))

    recent = {
        kind
        for example in examples[-MAX_RUNS_TO_REMEMBER:]
        for kind in example.fill_counts
    }
    normal = {
        kind: {name: each for name, each in fields.items() if each.is_normally_filled}
        for kind, fields in histories.items()
        if kind in recent
    }
    needed = {each.best_run for fields in normal.values() for each in fields.values()}
    in_order = [example.run for example in examples if example.run in needed]
    return Baseline(
        {
            kind: {name: each.best_rate for name, each in fields.items()}
            for kind, fields in normal.items()
        },
        frozenset(in_order[-MAX_RUNS_TO_REMEMBER:]),
    )


def read_accepted_run(folder: Path) -> str:
    """The id of the run that the user called normal, or an empty text.

    Raises ``ValueError`` or ``OSError`` if the file is damaged.
    """
    try:
        text = (folder / ACCEPTED_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("run"), str):
        raise ValueError(f"{folder / ACCEPTED_FILE} has the wrong form")
    run: str = data["run"]
    return run


def write_accepted_run(folder: Path, run: str) -> None:
    path = folder / ACCEPTED_FILE
    # Replaced at once, so that a spider that starts now never reads half a file.
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"run": run}) + "\n", encoding="utf-8")
    temporary.replace(path)
