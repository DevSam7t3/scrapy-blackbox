"""Runs ``scrapy blackbox`` inside the test process."""

from __future__ import annotations

from argparse import ArgumentParser
from pathlib import Path
from typing import Any

from scrapy.settings import Settings

from scrapy_blackbox.commands import BlackboxCommand


def execute(
    folder: Path,
    *arguments: str,
    command_line: dict[str, Any] | None = None,
    **project: Any,
) -> int:
    command = BlackboxCommand()
    command.settings = Settings({"BLACKBOX_DIR": str(folder)} | project)
    command.settings.setdict(command_line or {}, priority="cmdline")
    parser = ArgumentParser(conflict_handler="resolve")
    command.add_options(parser)
    options, names = parser.parse_known_args(arguments)
    command.run(names, options)
    return command.exitcode
