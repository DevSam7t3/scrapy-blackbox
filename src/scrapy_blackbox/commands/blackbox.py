"""Reads the command line, and calls one of the subcommands."""

from __future__ import annotations

import os
import sys
from argparse import ArgumentParser, Namespace, RawDescriptionHelpFormatter
from collections.abc import Callable
from io import TextIOWrapper
from pathlib import Path

from scrapy.commands import ScrapyCommand, ScrapyHelpFormatter
from scrapy.exceptions import UsageError

from scrapy_blackbox.commands.accept import accept
from scrapy_blackbox.commands.clean import clean
from scrapy_blackbox.commands.common import (
    NOTHING_FOUND,
    CommandError,
    Context,
)
from scrapy_blackbox.commands.diff import diff
from scrapy_blackbox.commands.export import export
from scrapy_blackbox.commands.replay import (
    argument,
    not_empty,
    positive_number,
    replay_command,
)
from scrapy_blackbox.commands.report import report
from scrapy_blackbox.commands.runs import runs
from scrapy_blackbox.commands.show import show
from scrapy_blackbox.commands.slow import slow
from scrapy_blackbox.commands.watch import (
    RESULT_FILE,
    end_with_parent,
    write_result,
)
from scrapy_blackbox.commands.why import why
from scrapy_blackbox.config import Config, recordings_folder
from scrapy_blackbox.store.reader import RecordingError
from scrapy_blackbox.text import json_text, printable

Subcommand = Callable[[Context, list[str]], int]

# The numbers are how many arguments a subcommand accepts.
SUBCOMMANDS: dict[str, tuple[Subcommand, range]] = {
    "runs": (runs, range(2)),
    "clean": (clean, range(2)),
    "why": (why, range(1, 3)),
    "show": (show, range(1, 3)),
    "replay": (replay_command, range(1, 2)),
    "accept": (accept, range(1, 2)),
    "export": (export, range(1, 2)),
    "report": (report, range(1, 2)),
    "diff": (diff, range(1, 3)),
    "slow": (slow, range(1, 2)),
}

# These work on the folder of a spider, and not on a single file.
ONLY_WITH_FOLDER = ("clean", "accept")

# These work on all runs of a spider.
WITHOUT_RUN = ("clean", "runs")

DESCRIPTION = """
runs [spider]: list the recordings.
clean [spider]: show which old recordings can be deleted. Add --yes to do it.
why <spider> <url>: explain what happened to a page.
show <spider> <url>: print a saved page, or open it with --open.
replay <spider>: run the current code on the saved pages, without the network, and
    show what is different.
accept <spider>: the site really changed, so make the newest run the new normal for
    warnings about empty fields and missing items.
export <spider>: write the recording to one file, for another computer. With options
    such as --failed, only these pages and what belongs to them.
report <spider>: write a page that shows the crawl in a browser. See --open.
diff <spider> [url]: compare a page that lacks a field with one that has it, and show
    what changed around the value. Name the field with --field.
slow <spider>: show where the time of the crawl went, and what limits its speed.
"""


class HelpFormatter(RawDescriptionHelpFormatter, ScrapyHelpFormatter):
    """Keeps the lines of the description, with one command in each."""


class BlackboxCommand(ScrapyCommand):
    """Has several subcommands, so that it takes only one name."""

    requires_project = False
    # A replay prepares its own event loop. The other commands need none, and must work
    # if a spider cannot be imported.
    requires_crawler_process = False
    default_settings = {"LOG_ENABLED": False}  # noqa: RUF012

    def syntax(self) -> str:
        return f"<{'|'.join(SUBCOMMANDS)}> [spider] [url]"

    def short_desc(self) -> str:
        return "Work with the recordings of scrapy-blackbox"

    def long_desc(self) -> str:
        return DESCRIPTION

    def add_options(self, parser: ArgumentParser) -> None:
        super().add_options(parser)
        parser.formatter_class = HelpFormatter
        group = parser.add_argument_group(title="Recordings")
        group.add_argument("--dir", help="folder with the recordings")
        group.add_argument(
            "--file",
            type=not_empty,
            help="one recording, such as an export, instead of the folder",
        )
        group.add_argument(
            "-o",
            "--output",
            metavar="FILE",
            type=not_empty,
            help="export, report: the new file",
        )
        group.add_argument("--json", action="store_true", help="print JSON")
        group.add_argument(
            "--run",
            metavar="ID",
            help="the run, if not the newest. Not for runs and clean",
        )
        group.add_argument(
            "--request",
            type=not_empty,
            metavar="ID",
            help="why, show, replay, diff: the request, instead of a URL",
        )
        group.add_argument(
            "--open",
            action="store_true",
            help="show, report, replay --html: open it in a browser",
        )
        group.add_argument("--yes", action="store_true", help="clean: really delete")
        group.add_argument(
            "--all",
            action="store_true",
            help="clean: delete every run that has ended, also protected ones",
        )

        group = parser.add_argument_group(title="Pages to replay or export")
        group.add_argument("--url", type=not_empty, help="only this page")
        group.add_argument(
            "--callback", metavar="NAME", type=not_empty, help="only its pages"
        )
        group.add_argument("--tag", type=not_empty, help="only pages with this tag")
        group.add_argument(
            "--failed", action="store_true", help="only pages that failed in the crawl"
        )
        group.add_argument(
            "--limit",
            metavar="N",
            type=positive_number,
            help="at most so many pages, failed ones first",
        )
        group.add_argument(
            "--field",
            metavar="NAME",
            type=not_empty,
            help="replay: compare only this field. diff: the field that is empty",
        )
        group.add_argument(
            "-a",
            dest="argument",
            metavar="NAME=VALUE",
            type=argument,
            action="append",
            help="replace an argument of the recorded spider",
        )
        group.add_argument(
            "--watch",
            action="store_true",
            help="replay again each time you save the code, at most 20 pages",
        )
        group.add_argument(
            "--html",
            action="store_true",
            help="replay: also write a report with the results",
        )
        group.add_argument(
            "--no-bodies",
            action="store_true",
            help="report, replay --html: without the saved pages",
        )
        group.add_argument(
            "--no-spider-middlewares",
            action="store_true",
            help="without the spider middlewares of the project",
        )
        group.add_argument(
            "--no-selectors",
            action="store_true",
            help="do not look for selectors that match nothing",
        )

    def run(self, args: list[str], opts: Namespace) -> None:
        if not args:
            raise UsageError
        name, *arguments = args
        if name not in SUBCOMMANDS:
            known = ", ".join(SUBCOMMANDS)
            raise UsageError(
                f"There is no command {name}, only {known}", print_help=False
            )
        subcommand, accepted = SUBCOMMANDS[name]
        if len(arguments) not in accepted:
            raise UsageError(
                _wrong_number_text(name, arguments, accepted), print_help=False
            )
        assert self.settings is not None
        try:
            config = Config.from_settings(self.settings)
        except ValueError as error:
            raise UsageError(str(error), print_help=False) from error
        if opts.file and name in ONLY_WITH_FOLDER:
            raise UsageError(f"{name} does not work with --file", print_help=False)
        if opts.run and name in WITHOUT_RUN:
            raise UsageError(f"{name} does not work with --run", print_help=False)
        folder = Path(opts.dir) if opts.dir else recordings_folder(config)
        # Removed, so that programs which the spider starts do not see it.
        result_file = os.environ.pop(RESULT_FILE, None)
        if result_file is not None:
            end_with_parent()
        context = Context(
            self.settings,
            config,
            opts,
            folder,
            None if result_file is None else Path(result_file),
        )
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


def _wrong_number_text(name: str, arguments: list[str], accepted: range) -> str:
    if len(arguments) < accepted.start:
        return f"Name the spider: scrapy blackbox {name} <spider>"
    unknown = " ".join(arguments[accepted.stop - 1 :])
    return f"{name} does not know what to do with: {unknown}"


def _call(subcommand: Subcommand, context: Context, arguments: list[str]) -> int:
    try:
        return subcommand(context, arguments)
    except (CommandError, RecordingError) as error:
        if context.result_file is not None:
            write_result(context.result_file, {"error": str(error)}, error)
        elif context.options.json:
            details = error.details if isinstance(error, CommandError) else {}
            print(json_text({"error": str(error)} | details))
        else:
            print(printable(str(error)))
        return NOTHING_FOUND
