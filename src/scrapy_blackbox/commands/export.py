"""``scrapy blackbox export``: write a recording to a file that can be copied."""

from __future__ import annotations

import shlex
from pathlib import Path

from scrapy_blackbox.commands.common import FINE, CommandError, Context
from scrapy_blackbox.commands.find import choose_pages
from scrapy_blackbox.commands.text import json_text, one_line, size_text
from scrapy_blackbox.store.export import ExportError
from scrapy_blackbox.store.export import export as write_export
from scrapy_blackbox.store.runs import Status, folder_name


def export(context: Context, arguments: list[str]) -> int:
    (spider,) = arguments
    run, *_ = context.runs_from_chosen(spider)
    default = f"{folder_name(spider)}-{run.id}.db"
    target = Path(context.options.output or default).expanduser()
    try:
        count = write_export(run.path, target, choose_pages(context, run, spider))
    except ExportError as error:
        raise CommandError(str(error)) from error
    if not count:
        raise CommandError(f"Nothing in run {run.id} fits these options.")
    size = target.stat().st_size
    if context.options.json:
        print(
            json_text(
                {"file": str(target), "run": run.id, "requests": count, "size": size}
            )
        )
        return FINE
    word = "request" if count == 1 else "requests"
    print(
        one_line(f"Wrote {target}: {count} {word} of run {run.id}, {size_text(size)}")
    )
    if run.status is Status.RUNNING:
        print("The crawl is still running, so this is what it saved until now.")
    print("It can hold private data, so be careful where you send it.")
    # A name that starts with "-" would be taken for an option.
    file = f"./{target}" if str(target).startswith("-") else str(target)
    command = ["scrapy", "blackbox", "replay", spider, "--file", file]
    print(one_line(f"Use it with: {shlex.join(command)}"))
    return FINE
