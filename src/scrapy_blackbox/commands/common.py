"""What several subcommands need."""

from __future__ import annotations

import json
from argparse import Namespace
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from scrapy.settings import BaseSettings

from scrapy_blackbox.config import Config
from scrapy_blackbox.store.runs import Run, Status, folder_name, list_runs

# Exit codes
FINE = 0
FAILURE_FOUND = 1
NOTHING_FOUND = 2


class CommandError(Exception):
    """Ends a command with a message, because it found nothing to work with."""


@dataclass(frozen=True, slots=True)
class Context:
    """The settings of the project and the options of the command."""

    settings: BaseSettings
    config: Config
    options: Namespace
    # The folder with one folder for each spider.
    folder: Path

    def runs_by_spider(self, spider: str | None = None) -> list[list[Run]]:
        """The runs of one spider, or of all, for each the newest first."""
        if spider is not None:
            folders = [self.folder / folder_name(spider)]
        else:
            folders = sorted(path for path in self.folder.glob("*") if path.is_dir())
        found = [runs for path in folders if (runs := list_runs(path))]
        if not found:
            raise CommandError(f"No recordings in {self.folder}")
        return found

    def runs_from_chosen(self, spider: str) -> list[Run]:
        """The run that the user chose, or else the newest, and all older ones."""
        (runs,) = self.runs_by_spider(spider)
        readable = [run for run in runs if run.status is not Status.UNREADABLE]
        wanted = self.options.run or ""
        matching = [run for run in readable if run.id.startswith(wanted)]
        if not matching:
            raise CommandError(f"No readable run {wanted!r} of {spider}")
        return readable[readable.index(matching[0]) :]


def print_json(data: Any) -> None:
    print(json.dumps(data, indent=2))


def size_text(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


def duration_text(seconds: float | None) -> str:
    return "" if seconds is None else str(timedelta(seconds=round(seconds)))


def printable(text: str) -> str:
    """Remove characters that could control the terminal.

    Recordings hold text from other people's websites.
    """
    return "".join(c if c.isprintable() or c in "\n\t" else "�" for c in text)


def print_columns(rows: list[list[str]], indent: str = "") -> None:
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    for row in rows:
        cells = (cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        print((indent + "  ".join(cells)).rstrip())
