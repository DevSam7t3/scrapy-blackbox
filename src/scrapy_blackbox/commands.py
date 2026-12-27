"""The ``scrapy blackbox`` command."""

from __future__ import annotations

import json
import sqlite3
from argparse import ArgumentParser, Namespace
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import Any

from scrapy.commands import ScrapyCommand
from scrapy.exceptions import UsageError
from scrapy.settings import SETTINGS_PRIORITIES, Settings
from scrapy.utils.project import data_path

from scrapy_blackbox.config import Config
from scrapy_blackbox.store.reader import RecordingError
from scrapy_blackbox.store.runs import (
    Run,
    RunInUseError,
    Status,
    count_rows,
    delete_run,
    folder_name,
    list_runs,
    protected_runs,
    runs_to_delete,
)

KEEP_RUNS = "BLACKBOX_KEEP_RUNS"

NOTHING_FOUND = 2
COULD_NOT_DELETE = 2

COMMAND_LINE_PRIORITY = SETTINGS_PRIORITIES["cmdline"]


class BlackboxCommand(ScrapyCommand):
    """Runs one of several subcommands, so that only one name is taken."""

    requires_project = False
    default_settings = {"LOG_ENABLED": False}  # noqa: RUF012

    def syntax(self) -> str:
        return "<runs|clean> [spider]"

    def short_desc(self) -> str:
        return "List and delete the recordings of scrapy-blackbox"

    def long_desc(self) -> str:
        return (
            "runs: list the recordings. "
            "clean: show which old recordings can be deleted, and delete them "
            "with --yes."
        )

    def add_options(self, parser: ArgumentParser) -> None:
        super().add_options(parser)
        group = parser.add_argument_group(title="Recordings")
        group.add_argument("--dir", help="folder with the recordings")
        group.add_argument("--json", action="store_true", help="print JSON")
        group.add_argument("--yes", action="store_true", help="clean: really delete")
        group.add_argument(
            "--all",
            action="store_true",
            help="clean: delete every run that has ended, also protected ones",
        )

    def run(self, args: list[str], opts: Namespace) -> None:
        commands = {"runs": self._runs, "clean": self._clean}
        if not args or args[0] not in commands or len(args) > 2:
            raise UsageError
        assert self.settings is not None
        try:
            config = Config.from_settings(self.settings)
        except ValueError as error:
            raise UsageError(str(error), print_help=False) from error
        folder = Path(opts.dir or data_path(config.dir))
        spider_folders = _spider_folders(folder, args[1] if len(args) == 2 else None)
        spiders = [runs for path in spider_folders if (runs := list_runs(path))]
        if not spiders:
            print("[]" if opts.json else f"No recordings in {folder}")
            self.exitcode = NOTHING_FOUND
            return
        commands[args[0]](spiders, opts, config)

    def _runs(self, spiders: list[list[Run]], opts: Namespace, config: Config) -> None:
        rows = []
        for runs in spiders:
            protected = protected_runs(runs)
            rows += [_describe(run, run.path in protected) for run in runs]
        if opts.json:
            print(json.dumps(rows, indent=2))
        else:
            _print_table(rows)

    def _clean(self, spiders: list[list[Run]], opts: Namespace, config: Config) -> None:
        rows = []
        for runs in spiders:
            protected = protected_runs(runs)
            if opts.all:
                chosen = [run for run in runs if run.can_be_deleted]
            else:
                chosen = runs_to_delete(runs, self._runs_to_keep(runs, config))
            for run in chosen:
                row = _describe(run, run.path in protected, with_counts=False)
                row |= self._delete(run) if opts.yes else {"result": "can be deleted"}
                rows.append(row)
        if opts.json:
            print(json.dumps(rows, indent=2))
            return
        for row in rows:
            note = " (protected)" if row["protected"] else ""
            size = _size_text(row["size"])
            print(f"{row['result']}{note}: {row['path']}  {size}")
        _print_summary(rows, spiders, is_deleted=opts.yes)

    def _delete(self, run: Run) -> dict[str, str]:
        try:
            delete_run(run)
        except (OSError, sqlite3.Error, RunInUseError) as error:
            self.exitcode = COULD_NOT_DELETE
            return {"result": "NOT deleted", "error": str(error)}
        return {"result": "deleted"}

    def _runs_to_keep(self, runs: list[Run], config: Config) -> int:
        """The larger of the project's number and the one that the spider used.

        A spider can have its own setting, which only its recordings show.
        """
        assert self.settings is not None
        priority = self.settings.getpriority(KEEP_RUNS)
        if priority == COMMAND_LINE_PRIORITY:
            return config.keep_runs
        saved = (_saved_runs_to_keep(run) for run in runs)
        newest = next((number for number in saved if number is not None), 0)
        return max(config.keep_runs, newest)


def _saved_runs_to_keep(run: Run) -> int | None:
    """The setting in a recording, or None if it has no valid one."""
    try:
        saved = json.loads(run.row["settings_json"])[KEEP_RUNS]
        return Config.from_settings(Settings({KEEP_RUNS: saved})).keep_runs
    except (KeyError, TypeError, ValueError):
        return None


def _spider_folders(folder: Path, spider: str | None) -> list[Path]:
    if spider is not None:
        return [folder / folder_name(spider)]
    return sorted(path for path in folder.glob("*") if path.is_dir())


def _describe(
    run: Run, is_protected: bool, *, with_counts: bool = True
) -> dict[str, Any]:
    counts: dict[str, int | None] = {}
    if with_counts:
        counts = dict.fromkeys(("requests", "pages", "failures", "items"))
        with suppress(RecordingError):
            counts |= count_rows(run)
    return {
        "spider": run.row.get("spider") or run.path.parent.name,
        "run": run.id,
        "status": run.status,
        "finish_reason": run.row.get("finish_reason"),
        "started_at": run.row.get("started_at"),
        "finished_at": run.row.get("finished_at"),
        "seconds": run.duration and run.duration.total_seconds(),
        **counts,
        "size": run.size,
        "protected": is_protected,
        "limit": run.limit_step.name.lower(),
        "path": str(run.path),
    }


def _print_summary(
    rows: list[dict[str, Any]], spiders: list[list[Run]], *, is_deleted: bool
) -> None:
    done = [row for row in rows if row["result"] != "NOT deleted"]
    names = ", ".join(sorted({row["spider"] for row in done}))
    size = _size_text(sum(row["size"] for row in done))
    if not rows:
        print("There is nothing to delete.")
    elif is_deleted:
        print(f"Deleted {len(done)} runs of {names or 'no spider'}, {size}.")
    else:
        print(f"Add --yes to delete these {len(done)} runs of {names}, {size}.")
    runs = [run for of_spider in spiders for run in of_spider]
    for status in (Status.RUNNING, Status.UNREADABLE):
        count = sum(run.status is status for run in runs)
        if count:
            print(f"Left alone, because they are {status}: {count}")


def _print_table(rows: list[dict[str, Any]]) -> None:
    header = ("SPIDER", "RUN", "STATUS", "TIME", "PAGES", "FAILURES", "ITEMS", "SIZE")
    table = [[*header, "NOTES"]]
    for row in rows:
        notes = ["protected"] if row["protected"] else []
        if row["limit"] != "nothing":
            notes.append("size limit reached")
        counts = [row[name] for name in ("pages", "failures", "items")]
        table.append(
            [
                row["spider"],
                row["run"],
                row["finish_reason"] or row["status"],
                _duration_text(row["seconds"]),
                *("" if count is None else str(count) for count in counts),
                _size_text(row["size"]),
                ", ".join(notes),
            ]
        )
    widths = [max(map(len, column)) for column in zip(*table, strict=True)]
    for line in table:
        cells = (cell.ljust(width) for cell, width in zip(line, widths, strict=True))
        print("  ".join(cells).rstrip())


def _duration_text(seconds: float | None) -> str:
    return "" if seconds is None else str(timedelta(seconds=round(seconds)))


def _size_text(size: int) -> str:
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1024 / 1024:.1f} MB"
