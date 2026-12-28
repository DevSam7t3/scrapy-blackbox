"""Learns how often each field is normally filled, from earlier runs.

The best rate counts, and not the one of the previous run. Otherwise a field that is
lost in small steps would never be noticed.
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
MIN_ITEMS_TO_WARN = 10

# Lies next to the recordings, so that nothing in them has to change.
ACCEPTED_FILE = "accepted-run.json"


@dataclass(frozen=True, slots=True)
class HealthyRun:
    """A run that ended without a warning, as far as it matters here."""

    run: Hashable
    fill_counts: dict[ItemKind, FillCounts]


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


def learn(healthy_runs: Iterable[HealthyRun]) -> Baseline:
    """Find the fields that are nearly always filled. The newest run comes last."""
    best: dict[tuple[ItemKind, str], tuple[float, Hashable]] = {}
    for healthy in healthy_runs:
        for kind, count in healthy.fill_counts.items():
            if count.items < ENOUGH_ITEMS:
                continue
            for name in count.filled:
                rate = count.rate(name)
                if rate >= best.get((kind, name), (0.0, None))[0]:
                    best[kind, name] = (rate, healthy.run)
    rates: dict[ItemKind, dict[str, float]] = {}
    runs: set[Hashable] = set()
    for (kind, name), (rate, run) in best.items():
        # Also a kind without such a field is known now.
        normal = rates.setdefault(kind, {})
        runs.add(run)
        if rate >= NORMAL_FILL_RATE:
            normal[name] = rate
    return Baseline(rates, frozenset(runs))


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
