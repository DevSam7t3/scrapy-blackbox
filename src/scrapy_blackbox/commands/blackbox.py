"""Reads the command line, and calls one of the subcommands."""

from __future__ import annotations

import os
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from io import TextIOWrapper
from pathlib import Path

from scrapy.commands import ScrapyCommand
from scrapy.exceptions import UsageError
from scrapy.utils.project import data_path

from scrapy_blackbox.commands.clean import clean
from scrapy_blackbox.commands.common import (
    NOTHING_FOUND,
    CommandError,
    Context,
)
from scrapy_blackbox.commands.runs import runs
from scrapy_blackbox.commands.show import show
from scrapy_blackbox.commands.text import json_text, printable
from scrapy_blackbox.commands.why import why
from scrapy_blackbox.config import Config
from scrapy_blackbox.store.reader import RecordingError

Subcommand = Callable[[Context, list[str]], int]

# The numbers are how many arguments a subcommand accepts.
SUBCOMMANDS: dict[str, tuple[Subcommand, range]] = {
    "runs": (runs, range(2)),
    "clean": (clean, range(2)),
    "why": (why, range(1, 3)),
    "show": (show, range(1, 3)),
}

DESCRIPTION = """
runs [spider]: list the recordings.
clean [spider]: show which old recordings can be deleted. Add --yes to do it.
why <spider> <url>: explain what happened to a page.
show <spider> <url>: print a saved page, or open it with --open.
"""


class BlackboxCommand(ScrapyCommand):
    """Has several subcommands, so that it takes only one name."""

    requires_project = False
    default_settings = {"LOG_ENABLED": False}  # noqa: RUF012

    def syntax(self) -> str:
        return f"<{'|'.join(SUBCOMMANDS)}> [spider] [url]"

    def short_desc(self) -> str:
        return "Work with the recordings of scrapy-blackbox"

    def long_desc(self) -> str:
        return DESCRIPTION

    def add_options(self, parser: ArgumentParser) -> None:
        super().add_options(parser)
        group = parser.add_argument_group(title="Recordings")
        group.add_argument("--dir", help="folder with the recordings")
        group.add_argument("--json", action="store_true", help="print JSON")
        group.add_argument(
            "--run", metavar="ID", help="why, show: the run, if not the newest"
        )
        group.add_argument(
            "--request", metavar="ID", help="why, show: the request, instead of a URL"
        )
        group.add_argument(
            "--open", action="store_true", help="show: open the page in a browser"
        )
        group.add_argument("--yes", action="store_true", help="clean: really delete")
        group.add_argument(
            "--all",
            action="store_true",
            help="clean: delete every run that has ended, also protected ones",
        )

    def run(self, args: list[str], opts: Namespace) -> None:
        name, *arguments = args or [""]
        subcommand, accepted = SUBCOMMANDS.get(name, (None, range(0)))
        if subcommand is None or len(arguments) not in accepted:
            raise UsageError
        assert self.settings is not None
        try:
            config = Config.from_settings(self.settings)
        except ValueError as error:
            raise UsageError(str(error), print_help=False) from error
        folder = Path(opts.dir or data_path(config.dir))
        context = Context(self.settings, config, opts, folder)
        if isinstance(sys.stdout, TextIOWrapper):
            # Not every terminal can show every character.
            sys.stdout.reconfigure(errors="replace")
        try:
            self.exitcode = _call(subcommand, context, arguments)
            sys.stdout.flush()
        except BrokenPipeError:
            # The reader, such as "head", has seen enough. Without this, Python
            # would complain when it closes the output.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def _call(subcommand: Subcommand, context: Context, arguments: list[str]) -> int:
    try:
        return subcommand(context, arguments)
    except (CommandError, RecordingError) as error:
        if context.options.json:
            details = error.details if isinstance(error, CommandError) else {}
            print(json_text({"error": str(error)} | details))
        else:
            print(printable(str(error)))
        return NOTHING_FOUND
