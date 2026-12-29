"""What several subcommands need."""

from __future__ import annotations

from argparse import Namespace
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from scrapy.settings import BaseSettings

from scrapy_blackbox.config import Config
from scrapy_blackbox.store.reader import open_recording
from scrapy_blackbox.store.runs import Run, Status, folder_name, list_runs, read_run

# Exit codes
FINE = 0
FAILURE_FOUND = 1
NOTHING_FOUND = 2


class CommandError(Exception):
    """Ends a command with a message, because it found nothing to work with.

    ``details`` are added to the JSON output.
    """

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details


@dataclass(frozen=True, slots=True)
class Context:
    """The settings of the project and the options of the command."""

    settings: BaseSettings
    config: Config
    options: Namespace
    # The folder with one folder for each spider.
    folder: Path
    # Where to write the result, if ``replay --watch`` started this command.
    result_file: Path | None = None

    def runs_by_spider(self, spider: str | None = None) -> list[list[Run]]:
        """The runs of one spider, or of all, for each the newest first."""
        if self.options.file:
            return [[self._run_in_file(spider)]]
        if spider is not None:
            folders = [self.folder / folder_name(spider)]
        else:
            folders = sorted(path for path in self.folder.glob("*") if path.is_dir())
        found = [runs for path in folders if (runs := list_runs(path))]
        if not found:
            raise CommandError(self._nothing_text(spider))
        return found

    def _nothing_text(self, spider: str | None) -> str:
        if spider is None or not self.folder.is_dir():
            return f"No recordings in {self.folder}"
        names = {
            run.row["spider"]
            for path in self.folder.iterdir()
            for run in list_runs(path)[:1]
            if run.row.get("spider")
        }
        known = f". It has: {', '.join(sorted(names))}" if names else ""
        return f"No recordings of {spider} in {self.folder}{known}"

    def _run_in_file(self, spider: str | None) -> Run:
        path = Path(self.options.file).expanduser()
        if not path.is_file():
            raise CommandError(f"There is no file {path}")
        run = read_run(path)
        if run.status is Status.UNREADABLE:
            # Raises the reason.
            with open_recording(path) as connection:
                connection.execute("SELECT * FROM run").fetchall()
            raise CommandError(f"{path} is not a complete recording")
        recorded = run.row.get("spider")
        if spider not in (None, recorded):
            raise CommandError(f"{path} is a recording of {recorded}, not of {spider}")
        run_id = run.row.get("run_id")
        return replace(run, original_id=run_id if isinstance(run_id, str) else None)

    def runs_from_chosen(self, spider: str) -> list[Run]:
        """The run that the user chose, or else the newest, and all older ones."""
        (runs,) = self.runs_by_spider(spider)
        readable = [run for run in runs if run.status is not Status.UNREADABLE]
        wanted = self.options.run
        matching = [run for run in readable if run.id.startswith(wanted or "")]
        if not matching:
            which = f" that starts with {wanted}" if wanted else ""
            raise CommandError(f"{spider} has no readable run{which}")
        if wanted and len(matching) > 1:
            names = ", ".join(run.id for run in matching[:10])
            raise CommandError(f"Several runs start with {wanted}: {names}")
        return readable[readable.index(matching[0]) :]
