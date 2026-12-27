"""The ``scrapy blackbox`` command."""

from __future__ import annotations

import json
from argparse import ArgumentParser, Namespace
from datetime import datetime
from pathlib import Path
from typing import Any

from scrapy.commands import ScrapyCommand
from scrapy.exceptions import UsageError
from scrapy.utils.project import data_path

from scrapy_blackbox.config import Config
from scrapy_blackbox.limits import LimitStep
from scrapy_blackbox.store.reader import RecordingError
from scrapy_blackbox.store.runs import (
    Run,
    Status,
    count_rows,
    delete_run,
    folder_name,
    list_runs,
    protected_runs,
    runs_to_delete,
)

NOTHING_FOUND = 2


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
        runs = {path: list_runs(path) for path in spider_folders}
        if not any(runs.values()):
            print(f"No recordings in {folder}")
            self.exitcode = NOTHING_FOUND
            return
        commands[args[0]](list(runs.values()), opts, config)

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
        chosen: list[Run] = []
        for runs in spiders:
            if opts.all:
                chosen += [run for run in runs if run.can_be_deleted]
            else:
                chosen += runs_to_delete(runs, config.keep_runs)
        if opts.yes:
            for run in chosen:
                delete_run(run)
        if opts.json:
            result = {"runs": [str(run.path) for run in chosen], "deleted": opts.yes}
            print(json.dumps(result, indent=2))
            return
        for run in chosen:
            print(f"{run.path}  {_size_text(run.size)}")
        total = _size_text(sum(run.size for run in chosen))
        if not chosen:
            print("There is nothing to delete.")
        elif opts.yes:
            print(f"Deleted {len(chosen)} runs, {total}.")
        else:
            print(f"These {len(chosen)} runs, {total}, are deleted if you add --yes.")


def _spider_folders(folder: Path, spider: str | None) -> list[Path]:
    if spider is not None:
        return [folder / folder_name(spider)]
    return sorted(path for path in folder.glob("*") if path.is_dir())


def _describe(run: Run, is_protected: bool) -> dict[str, Any]:
    counts = dict.fromkeys(("requests", "pages", "failures", "items"))
    status = run.status
    if status is not Status.UNREADABLE:
        try:
            counts |= count_rows(run)
        except RecordingError:
            status = Status.UNREADABLE
    return {
        "spider": run.row.get("spider") or run.path.parent.name,
        "run": run.id,
        "status": status,
        "finish_reason": run.row.get("finish_reason"),
        "started_at": run.row.get("started_at"),
        "finished_at": run.row.get("finished_at"),
        **counts,
        "size": run.size,
        "protected": is_protected,
        "limit": LimitStep(run.row.get("limit_step") or 0).name.lower(),
        "path": str(run.path),
    }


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
                _duration_text(row["started_at"], row["finished_at"]),
                *("" if count is None else str(count) for count in counts),
                _size_text(row["size"]),
                ", ".join(notes),
            ]
        )
    widths = [max(map(len, column)) for column in zip(*table, strict=True)]
    for line in table:
        cells = (cell.ljust(width) for cell, width in zip(line, widths, strict=True))
        print("  ".join(cells).rstrip())


def _duration_text(started_at: str | None, finished_at: str | None) -> str:
    if started_at is None or finished_at is None:
        return ""
    duration = datetime.fromisoformat(finished_at) - datetime.fromisoformat(started_at)
    return str(duration).partition(".")[0]


def _size_text(size: int) -> str:
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1024 / 1024:.1f} MB"
