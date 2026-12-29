"""``scrapy blackbox replay``: run the current callbacks on recorded pages."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import sys
import traceback
from argparse import ArgumentTypeError
from collections import Counter, defaultdict
from collections.abc import Callable, Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any, TypeVar

from scrapy import Spider
from scrapy.settings import Settings
from scrapy.spiderloader import get_spider_loader
from scrapy.utils.log import configure_logging
from scrapy.utils.reactor import install_reactor, is_reactor_installed

from scrapy_blackbox.codec import TYPE
from scrapy_blackbox.commands.common import (
    FAILURE_FOUND,
    FINE,
    CommandError,
    Context,
)
from scrapy_blackbox.commands.find import choose_pages
from scrapy_blackbox.commands.report import check_target, create_report
from scrapy_blackbox.commands.watch import DEFAULT_LIMIT, watch, write_result
from scrapy_blackbox.redact import REDACTED, is_redacted
from scrapy_blackbox.replay import PageResult, ReplayOptions, ReplayReport, replay
from scrapy_blackbox.replay.compare import Comparison, ItemPair, Outcome
from scrapy_blackbox.replay.report import EmptySelector
from scrapy_blackbox.store.reader import RecordingError, count_pages
from scrapy_blackbox.store.runs import Run
from scrapy_blackbox.text import (
    columns,
    json_text,
    one_line,
    own_frames,
    printable,
    shorten,
    value_text,
)

T = TypeVar("T")

# The most important ones first.
OUTCOMES_IN_DETAIL = (
    Outcome.BROKEN,
    Outcome.UNCERTAIN,
    Outcome.CHANGED,
    Outcome.CANNOT_REPLAY,
    Outcome.FIXED,
)

INTERRUPTED = "The replay was interrupted."

MAX_GROUPS = 10
MAX_NAMES = 8
MAX_URL_LENGTH = 300
MAX_URLS = 3
MAX_VALUES = 5
MAX_SELECTORS = 10


def not_empty(text: str) -> str:
    """An empty option often comes from a variable of a script that is not set."""
    if not text.strip():
        raise ArgumentTypeError("it is empty")
    return text


def positive_number(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise ArgumentTypeError(f"{text!r} is not a number of 1 or more")
    return int(text)


def argument(text: str) -> tuple[str, str]:
    name, separator, value = text.partition("=")
    if not separator or not name:
        raise ArgumentTypeError(f"{text!r} does not have the form NAME=VALUE")
    return name, value


def replay_command(context: Context, arguments: list[str]) -> int:
    (spider_name,) = arguments
    if context.options.watch and context.result_file is None:
        if context.options.json:
            raise CommandError("--watch has no JSON output")
        # Mistakes such as a missing recording end the command.
        context.runs_from_chosen(spider_name)
        return watch()
    run, *_ = context.runs_from_chosen(spider_name)
    if context.options.html:
        check_target(context)
    pages = choose_pages(context, run, spider_name)
    if context.result_file is not None and pages.limit is None:
        pages = replace(pages, limit=DEFAULT_LIMIT)
    options = ReplayOptions(
        pages=pages,
        spider_args=dict(context.options.argument or []),
        only_field=context.options.field,
        use_spider_middlewares=not context.options.no_spider_middlewares,
        track_selectors=not context.options.no_selectors,
    )
    n_parsed, n_replayable = count_pages(run.path)
    if not n_replayable:
        raise CommandError(
            f"Run {run.id} has no page that can be replayed. A replay needs pages "
            'that were recorded at the level "full" with their body, and that a '
            "callback handled, not an errback."
        )
    report = _run(context, run, spider_name, options)
    if not report.pages:
        raise CommandError(_no_page_text(run, options, n_replayable))
    _check_field(report, options.only_field)
    if hidden := n_parsed - n_replayable:
        report.notes.append(
            f"{hidden} more {_plural('page', hidden)} cannot be replayed, because the "
            "recording does not have the body or the input."
        )
    if context.result_file is not None:
        result = _to_json(run, spider_name, report) | {"recording": str(run.path)}
        write_result(context.result_file, result)
        return FINE
    print(
        json_text(_to_json(run, spider_name, report))
        if context.options.json
        else _to_text(run, spider_name, report)
    )
    if context.options.html:
        create_report(context, run, spider_name, _to_json(run, spider_name, report))
    return FINE if all(page.is_fine for page in report.pages) else FAILURE_FOUND


def _run(
    context: Context, run: Run, spider_name: str, options: ReplayOptions
) -> ReplayReport:
    settings = Settings()
    settings.update(context.settings)
    # What the spider prints must not end up in our own output.
    with contextlib.redirect_stdout(sys.stderr):
        try:
            prepare_event_loop(settings)
            spider_class = _load_spider(settings, spider_name)
            return run_in_event_loop(
                lambda: replay(spider_class, run.path, settings, options)
            )
        except (CommandError, RecordingError):
            raise
        except KeyboardInterrupt as error:
            raise CommandError(INTERRUPTED) from error
        except SystemExit as error:
            raise CommandError(
                f"The spider ended the program with SystemExit({error.code!r})."
            ) from error
        except Exception as error:
            text = f"{type(error).__name__}: {error}"
            for name, value in options.spider_args.items():
                if is_redacted(
                    context.config.redactor().spider_args({name: value})[name]
                ):
                    text = text.replace(value, REDACTED)
            raise CommandError(f"The spider could not start: {text}") from error


def _no_page_text(run: Run, options: ReplayOptions, n_replayable: int) -> str:
    text = f"No replayable page of run {run.id} fits these options."
    if options.pages.request_ids is not None:
        return (
            f"{text} The body of this page is not saved, or a callback only awaited "
            "it. Then replay the page of that callback."
        )
    return f"{text} It has {n_replayable}."


def _check_field(report: ReplayReport, name: str | None) -> None:
    if name is None:
        return
    items = [item for page in report.pages for item in (*page.page.items, *page.items)]
    if not any(name in item for item in items):
        names = sorted({known for item in items for known in item})
        known_names = _names(names) or "nothing"
        raise CommandError(f'No item has a field "{name}". They have {known_names}.')


def prepare_event_loop(settings: Settings) -> None:
    """Do this before loading any spider, because its module can use the reactor."""
    configure_logging(settings)
    if not settings.getbool("TWISTED_REACTOR_ENABLED"):
        asyncio.set_event_loop(asyncio.new_event_loop())
    elif not is_reactor_installed():
        # Also if the project prefers another reactor, which a replay cannot use.
        install_reactor()


def _load_spider(settings: Settings, name: str) -> type[Spider]:
    # Commands do not always run in the folder that Python imports from.
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    try:
        loader = get_spider_loader(settings)
    except Exception as error:
        place = own_frames(traceback.format_exc())
        raise CommandError(f"The spiders cannot be loaded.\n{place}") from error
    if name not in loader.list():
        raise CommandError(f"The project has no spider named {name}")
    return loader.load(name)


def run_in_event_loop(start: Callable[[], Coroutine[Any, Any, T]]) -> T:
    if not is_reactor_installed():
        return asyncio.get_event_loop().run_until_complete(start())
    from twisted.internet import reactor as installed_reactor

    # Its type depends on the platform.
    reactor: Any = installed_reactor
    results: list[asyncio.Task[T]] = []

    def begin() -> None:
        task = asyncio.ensure_future(start())
        results.append(task)
        task.add_done_callback(lambda _: reactor.stop())

    reactor.callWhenRunning(begin)
    reactor.run()
    if not results or not results[0].done():
        raise CommandError(INTERRUPTED)
    return results[0].result()


# Text


def _to_text(run: Run, spider: str, report: ReplayReport) -> str:
    counts = Counter(page.outcome for page in report.pages)
    n_pages = len(report.pages)
    lines = [f"Replayed {n_pages} {_plural('page', n_pages)} of {spider}, run {run.id}"]
    rows = [[outcome, str(counts[outcome])] for outcome in Outcome if counts[outcome]]
    lines.append(columns(rows, "  "))
    still_failing = sum(page.still_fails for page in report.pages)
    notes = report.notes.copy()
    if still_failing:
        text = "page fails" if still_failing == 1 else "pages fail"
        notes.insert(0, f"{still_failing} {text} as in the crawl, or in another way.")
    notes += [f"A connection to {target} was blocked." for target in report.blocked]
    lines += [one_line(f"Note: {note}") for note in notes]
    paragraphs = ["\n".join(lines), *_groups_text(report.pages)]
    paragraphs += _selectors_text(report.empty_selectors())
    return "\n\n".join(paragraphs)


_URL = re.compile(r"https?://[^\s'\"<>)]+")


def _groups_text(pages: list[PageResult]) -> list[str]:
    """Describe pages with the same difference together."""
    groups: dict[tuple[Outcome, str, str], list[PageResult]] = defaultdict(list)
    for page in pages:
        if page.outcome is not Outcome.SAME:
            # Errors often name the page, which must not make a group of its own.
            difference = _URL.sub("<url>", _difference(page))
            key = (page.outcome, page.page.shown_callback, difference)
            groups[key].append(page)
    ordered = sorted(
        groups.items(),
        key=lambda group: (OUTCOMES_IN_DETAIL.index(group[0][0]), -len(group[1])),
    )
    texts = [_group_text(*key, members) for key, members in ordered[:MAX_GROUPS]]
    if len(ordered) > MAX_GROUPS:
        hidden = len(ordered) - MAX_GROUPS
        texts.append(f"... and {hidden} more kinds of difference. Use --json for all.")
    return texts


def _group_text(
    outcome: Outcome, callback: str, difference: str, pages: list[PageResult]
) -> str:
    n_pages = len(pages)
    lines = [
        one_line(
            f"{outcome}: {n_pages} {_plural('page', n_pages)}, {callback}: {difference}"
        )
    ]
    lines += [
        f"  {shorten(page.page.url, MAX_URL_LENGTH)}" for page in pages[:MAX_URLS]
    ]
    if (first := _difference(pages[0])) != difference:
        # The group names no URL, but often it is what matters.
        lines.append(f"    {one_line(first)}")
    if n_pages > MAX_URLS:
        lines.append(f"  ... and {n_pages - MAX_URLS} more")
    lines += [f"    {one_line(line)}" for line in _example(pages[0].comparison)]
    return "\n".join(lines)


def _difference(page: PageResult) -> str:
    """The kind of difference, without the values of this page."""
    if page.outcome is Outcome.CANNOT_REPLAY:
        return page.error or "unknown reason"
    comparison = page.comparison
    parts = []
    if comparison.has_other_error:
        parts.append(
            f"it raises {shorten(page.error)}"
            if page.error
            else "it raises no error now"
        )
    before, after = comparison.n_items
    if before != after:
        parts.append(f"{before} {_plural('item', before)} before, {after} now")
    if comparison.emptied_fields:
        parts.append(f"{_names(comparison.emptied_fields)} is empty now")
    if comparison.filled_fields:
        parts.append(f"{_names(comparison.filled_fields)} has a value now")
    if other := _fields_with_other_values(comparison):
        parts.append(f"{_names(other)} has another value")
    if comparison.has_other_classes:
        parts.append("another item class")
    before, after = comparison.n_requests
    if before != after:
        parts.append(f"{before} {_plural('request', before)} before, {after} now")
    elif comparison.new_requests:
        parts.append("it follows other requests")
    elif comparison.has_other_bodies:
        parts.append("it follows requests with another body")
    if not parts:
        parts.append("an item has a value that could not be saved")
    if page.doubts:
        parts.append(f"but {', '.join(page.doubts)}")
    if comparison.still_fails:
        parts.append("and the page still fails")
    return ", ".join(parts)


def _example(comparison: Comparison) -> list[str]:
    """Some values before and after."""
    lines = [
        line for pair in comparison.different_items for line in _changed_values(pair)
    ]
    lines += [
        f"no longer follows {shorten(text, MAX_URL_LENGTH)}"
        for text in comparison.lost_requests
    ]
    lines += [
        f"now follows {shorten(text, MAX_URL_LENGTH)}"
        for text in comparison.new_requests
    ]
    if len(lines) > MAX_VALUES:
        hidden = len(lines) - MAX_VALUES
        lines[MAX_VALUES:] = [f"... and {hidden} more differences"]
    return lines


def _changed_values(pair: ItemPair) -> list[str]:
    before, after = pair
    if before is None or after is None:
        item = before or after or {}
        return [f"{'new' if before is None else 'lost'} item: {_item_text(item)}"]
    return [
        f"{name}: {' -> '.join(_two_texts(before.get(name), after.get(name)))}"
        for name in {**before, **after}
        if _json(before.get(name)) != _json(after.get(name))
    ]


def _two_texts(before: Any, after: Any) -> tuple[str, str]:
    """Show two different values so that the difference can be seen."""
    texts = value_text(before), value_text(after)
    if texts[0] != texts[1]:
        return texts
    # They only differ after the part that is shown, or both count as empty.
    old, new = _json(before), _json(after)
    pairs = enumerate(zip(old, new, strict=False))
    first_difference = next((i for i, (a, b) in pairs if a != b), 0)
    start = max(0, first_difference - 20)
    dots = "..." if start else ""
    return shorten(dots + old[start:]), shorten(dots + new[start:])


def _item_text(item: dict[str, Any]) -> str:
    if TYPE in item:
        return value_text(item)
    return shorten(", ".join(f"{name}={value_text(v)}" for name, v in item.items()))


def _fields_with_other_values(comparison: Comparison) -> list[str]:
    known = {*comparison.emptied_fields, *comparison.filled_fields}
    return sorted(
        {
            name
            for before, after in comparison.different_items
            if before is not None and after is not None
            for name in before.keys() | after.keys()
            if name not in known and _json(before.get(name)) != _json(after.get(name))
        }
    )


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _selectors_text(selectors: list[EmptySelector]) -> list[str]:
    suspicious = [selector for selector in selectors if selector.is_suspicious]
    others = [selector for selector in selectors if not selector.is_suspicious]
    return [
        _selector_table(title, group)
        for title, group in (
            ("Selectors that matched nothing on pages with a problem:", suspicious),
            ("Also empty, which can be normal:", others),
        )
        if group
    ]


def _selector_table(title: str, selectors: list[EmptySelector]) -> str:
    rows = [
        [
            f"{_short_path(selector.place.file)}:{selector.place.line}",
            shorten(selector.place.query),
            _where_text(selector),
        ]
        for selector in selectors[:MAX_SELECTORS]
    ]
    lines = [title, columns(rows, "  ")]
    if len(selectors) > MAX_SELECTORS:
        lines.append(f"  ... and {len(selectors) - MAX_SELECTORS} more")
    return printable("\n".join(lines))


def _where_text(selector: EmptySelector) -> str:
    pages = f"{_plural('page', selector.n_pages)} of {selector.callback}"
    parts = []
    if selector.n_empty:
        parts.append(f"{selector.n_empty} of {selector.n_pages} {pages}")
    if selector.n_partial:
        parts.append(
            f"some matches on {selector.n_partial} of {selector.n_pages} {pages}"
        )
    return ", ".join(parts)


def _short_path(file: str) -> str:
    path = Path(file)
    folder = Path.cwd()
    return str(path.relative_to(folder) if path.is_relative_to(folder) else path)


def _names(names: list[str]) -> str:
    shown = [f'"{name}"' for name in names[:MAX_NAMES]]
    if len(names) > MAX_NAMES:
        shown.append(f"{len(names) - MAX_NAMES} more")
    return ", ".join(shown)


def _plural(word: str, count: int) -> str:
    return word if count == 1 else f"{word}s"


# JSON


def _to_json(run: Run, spider: str, report: ReplayReport) -> dict[str, Any]:
    counts = Counter(page.outcome for page in report.pages)
    return {
        "run": run.id,
        "spider": spider,
        "counts": {outcome: counts[outcome] for outcome in Outcome},
        "notes": report.notes,
        "blocked_connections": report.blocked,
        "pages": [_page_to_json(page) for page in report.pages],
        "empty_selectors": [
            {
                "file": selector.place.file,
                "line": selector.place.line,
                "place": f"{_short_path(selector.place.file)}:{selector.place.line}",
                "selector": selector.place.query,
                "where": _where_text(selector),
                "callback": selector.callback,
                "pages": selector.n_pages,
                "empty_pages": selector.n_empty,
                "partly_empty_pages": selector.n_partial,
                "is_suspicious": selector.is_suspicious,
            }
            for selector in report.empty_selectors()
        ],
    }


def _page_to_json(page: PageResult) -> dict[str, Any]:
    comparison = page.comparison
    return {
        "url": page.page.url,
        "request": page.page.request_id,
        "callback": page.page.shown_callback,
        "outcome": page.outcome,
        "difference": "" if page.outcome is Outcome.SAME else _difference(page),
        "still_fails": page.still_fails,
        "error": page.error,
        "doubts": page.doubts,
        "emptied_fields": comparison.emptied_fields,
        "filled_fields": comparison.filled_fields,
        "different_items": [
            {"before": before, "after": after}
            for before, after in comparison.different_items
        ],
        "lost_requests": comparison.lost_requests,
        "new_requests": comparison.new_requests,
        "has_other_request_bodies": comparison.has_other_bodies,
        "has_other_item_classes": comparison.has_other_classes,
        "has_other_error": comparison.has_other_error,
    }
