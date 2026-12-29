"""``scrapy blackbox runs``: list the recordings."""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from scrapy_blackbox.commands.common import FINE, Context
from scrapy_blackbox.store.reader import RecordingError
from scrapy_blackbox.store.runs import Run, count_rows, protected_runs
from scrapy_blackbox.text import columns, duration_text, json_text, size_text

HEADER = [
    "SPIDER",
    "RUN",
    "STATUS",
    "TIME",
    "PAGES",
    "FAILURES",
    "ITEMS",
    "SIZE",
    "NOTES",
]


def runs(context: Context, arguments: list[str]) -> int:
    rows = []
    for of_spider in context.runs_by_spider(*arguments):
        protected = protected_runs(of_spider)
        for run in of_spider:
            counts: dict[str, int | None]
            counts = dict.fromkeys(("requests", "pages", "failures", "items"))
            with suppress(RecordingError):
                counts |= count_rows(run)
            rows.append(describe(run, run.path in protected) | counts)
    if context.options.json:
        print(json_text(rows))
    else:
        print(columns([HEADER, *map(_to_cells, rows)]))
    return FINE


def describe(run: Run, is_protected: bool) -> dict[str, Any]:
    return {
        "spider": run.row.get("spider") or run.path.parent.name,
        "run": run.id,
        "status": run.status,
        "finish_reason": run.row.get("finish_reason"),
        "started_at": run.row.get("started_at"),
        "finished_at": run.row.get("finished_at"),
        "seconds": run.duration and run.duration.total_seconds(),
        "size": run.size,
        "protected": is_protected,
        "limit": run.limit_step.name.lower(),
        "dropped_fields": run.dropped_fields,
        "few_items": [name for name, _ in run.few_items()],
        "path": str(run.path),
    }


def _to_cells(row: dict[str, Any]) -> list[str]:
    notes = ["protected"] if row["protected"] else []
    if row["limit"] != "nothing":
        notes.append("size limit reached")
    if row["dropped_fields"]:
        fields = sorted({name.rpartition("/")[2] for name in row["dropped_fields"]})
        notes.append(f"often empty: {', '.join(fields)}")
    if row["few_items"]:
        notes.append(f"few items: {', '.join(row['few_items'])}")
    counts = [row[name] for name in ("pages", "failures", "items")]
    return [
        row["spider"],
        row["run"],
        row["finish_reason"] or row["status"],
        duration_text(row["seconds"]),
        *("" if count is None else str(count) for count in counts),
        size_text(row["size"]),
        ", ".join(notes),
    ]
