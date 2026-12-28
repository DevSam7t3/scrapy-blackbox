"""``scrapy blackbox report``: write a recording as an HTML page."""

from __future__ import annotations

import webbrowser
from pathlib import Path
from typing import Any

from scrapy_blackbox.commands.common import FINE, CommandError, Context
from scrapy_blackbox.commands.find import choose_pages
from scrapy_blackbox.report import ReportOptions, write_report
from scrapy_blackbox.store.runs import Run
from scrapy_blackbox.text import json_text, one_line, size_text


def report(context: Context, arguments: list[str]) -> int:
    (spider,) = arguments
    run, *_ = context.runs_from_chosen(spider)
    check_target(context)
    target = create_report(context, run, spider)
    if context.options.json:
        size = target.stat().st_size
        print(json_text({"file": str(target), "run": run.id, "size": size}))
    return FINE


def check_target(context: Context) -> None:
    """Find out before any work that a file would be replaced."""
    target = context.options.output
    if target and Path(target).expanduser().exists():
        raise CommandError(f"{target} exists already")


def create_report(
    context: Context, run: Run, spider: str, replay: dict[str, Any] | None = None
) -> Path:
    """Write the report that the options ask for, and say where it is."""
    options = context.options
    name = f"{run.path.stem}{'' if replay is None else '-replay'}.html"
    target = Path(options.output).expanduser() if options.output else None
    target = (target or run.path.with_name(name)).absolute()
    report_options = ReportOptions(
        choice=choose_pages(context, run, spider),
        has_bodies=context.config.report_bodies and not options.no_bodies,
        max_bytes=context.config.report_max_mb * 1024 * 1024,
        replay=replay,
    )
    try:
        write_report(run, target, report_options)
    except OSError as error:
        raise CommandError(f"Cannot write {target}: {error.strerror}") from error
    if not options.json:
        print(one_line(f"Report: {target} ({size_text(target.stat().st_size)})"))
        if options.open:
            if not webbrowser.open(target.as_uri()):
                print("Open this file in a browser.")
        elif replay is None:
            print("Add --open to see it in your browser.")
    return target
