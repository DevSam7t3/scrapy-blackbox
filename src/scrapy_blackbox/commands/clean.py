"""``scrapy blackbox clean``: delete old recordings."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from scrapy.settings import SETTINGS_PRIORITIES, Settings

from scrapy_blackbox.commands.common import FINE, NOTHING_FOUND, Context
from scrapy_blackbox.commands.runs import describe
from scrapy_blackbox.commands.text import json_text, one_line, size_text
from scrapy_blackbox.config import Config
from scrapy_blackbox.store.runs import (
    Run,
    RunInUseError,
    Status,
    delete_run,
    protected_runs,
    runs_to_delete,
)

KEEP_RUNS = "BLACKBOX_KEEP_RUNS"
COMMAND_LINE_PRIORITY = SETTINGS_PRIORITIES["cmdline"]

NOT_DELETED = "NOT deleted"


def clean(context: Context, arguments: list[str]) -> int:
    spiders = context.runs_by_spider(*arguments)
    is_deleting = context.options.yes
    rows = []
    for runs in spiders:
        protected = protected_runs(runs)
        for run in _choose(context, runs):
            result = _delete(run) if is_deleting else {"result": "can be deleted"}
            rows.append(describe(run, run.path in protected) | result)
    if context.options.json:
        print(json_text(rows))
    else:
        _print_rows(rows)
        _print_summary(rows, spiders, is_deleting)
    has_failed = any(row["result"] == NOT_DELETED for row in rows)
    return NOTHING_FOUND if has_failed else FINE


def _choose(context: Context, runs: list[Run]) -> list[Run]:
    if context.options.all:
        return [run for run in runs if run.can_be_deleted]
    return runs_to_delete(runs, _runs_to_keep(context, runs))


def _delete(run: Run) -> dict[str, str]:
    try:
        delete_run(run)
    except (OSError, sqlite3.Error, RunInUseError) as error:
        return {"result": NOT_DELETED, "error": str(error)}
    return {"result": "deleted"}


def _runs_to_keep(context: Context, runs: list[Run]) -> int:
    """The larger of the project's number and the one that the spider used.

    A spider can have its own setting, which only its recordings show.
    """
    if context.settings.getpriority(KEEP_RUNS) == COMMAND_LINE_PRIORITY:
        return context.config.keep_runs
    saved = (_saved_runs_to_keep(run) for run in runs)
    newest = next((number for number in saved if number is not None), 0)
    return max(context.config.keep_runs, newest)


def _saved_runs_to_keep(run: Run) -> int | None:
    """The setting in a recording, or None if it has no valid one."""
    try:
        saved = json.loads(run.row["settings_json"])[KEEP_RUNS]
        return Config.from_settings(Settings({KEEP_RUNS: saved})).keep_runs
    except (KeyError, TypeError, ValueError):
        return None


def _print_rows(rows: list[dict[str, Any]]) -> None:
    for row in rows:
        note = " (protected)" if row["protected"] else ""
        size = size_text(row["size"])
        print(one_line(f"{row['result']}{note}: {row['path']}  {size}"))


def _print_summary(
    rows: list[dict[str, Any]], spiders: list[list[Run]], is_deleting: bool
) -> None:
    done = [row for row in rows if row["result"] != NOT_DELETED]
    names = one_line(", ".join(sorted({row["spider"] for row in done})))
    size = size_text(sum(row["size"] for row in done))
    if not rows:
        print("There is nothing to delete.")
    elif is_deleting:
        print(f"Deleted {len(done)} runs of {names or 'no spider'}, {size}.")
    else:
        print(f"Add --yes to delete these {len(done)} runs of {names}, {size}.")
    runs = [run for of_spider in spiders for run in of_spider]
    for status in (Status.RUNNING, Status.UNREADABLE):
        count = sum(run.status is status for run in runs)
        if count:
            print(f"Left alone, because they are {status}: {count}")
