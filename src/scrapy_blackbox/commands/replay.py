"""``scrapy blackbox replay``: run the current callbacks on recorded pages."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from argparse import ArgumentTypeError
from collections import Counter, defaultdict
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, TypeVar

from scrapy import Spider
from scrapy.settings import Settings
from scrapy.spiderloader import get_spider_loader
from scrapy.utils.reactor import is_asyncio_reactor_installed, is_reactor_installed

from scrapy_blackbox.codec import TYPE
from scrapy_blackbox.commands.common import (
    FAILURE_FOUND,
    FINE,
    CommandError,
    Context,
)
from scrapy_blackbox.commands.find import find_attempts
from scrapy_blackbox.commands.text import (
    columns,
    json_text,
    one_line,
    printable,
    shorten,
    value_text,
)
from scrapy_blackbox.replay import PageResult, ReplayOptions, ReplayReport, replay
from scrapy_blackbox.replay.compare import Comparison, ItemPair, Outcome
from scrapy_blackbox.replay.report import EmptySelector
from scrapy_blackbox.store.reader import PageChoice, count_pages
from scrapy_blackbox.store.runs import Run

T = TypeVar("T")

# Everything else shows a difference or a failure.
FINE_OUTCOMES = (Outcome.SAME, Outcome.FIXED)

# The most important ones first.
OUTCOMES_IN_DETAIL = (
    Outcome.BROKEN,
    Outcome.UNCERTAIN,
    Outcome.CHANGED,
    Outcome.CANNOT_REPLAY,
    Outcome.FIXED,
)

MAX_GROUPS = 10
MAX_URLS = 3
MAX_VALUES = 5
MAX_SELECTORS = 10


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
    run, *_ = context.runs_from_chosen(spider_name)
    options = ReplayOptions(
        pages=_choose_pages(context, run, spider_name),
        spider_args=dict(context.options.argument or []),
        only_field=context.options.field,
        use_spider_middlewares=not context.options.no_spider_middlewares,
        track_selectors=not context.options.no_selectors,
    )
    n_parsed, n_replayable = count_pages(run.path)
    if not n_replayable:
        raise CommandError(
            f"Run {run.id} has no page that can be replayed. A replay needs pages "
            'that were recorded at the level "full" with their body.'
        )
    spider_class = _load_spider(context, spider_name)
    settings = Settings()
    settings.update(context.settings)
    try:
        report = run_in_event_loop(
            lambda: replay(spider_class, run.path, settings, options)
        )
    except (CommandError, asyncio.CancelledError):
        raise
    except Exception as error:
        raise CommandError(
            f"The spider could not start: {type(error).__name__}: {error}"
        ) from error
    if not report.pages:
        raise CommandError(
            f"No replayable page of run {run.id} fits these options. It has "
            f"{n_replayable}."
        )
    if n_parsed > n_replayable:
        report.notes.append(
            f"{n_parsed - n_replayable} more pages cannot be replayed, because the "
            "recording does not have their body or their input."
        )
    print(
        json_text(_to_json(run, spider_name, report))
        if context.options.json
        else _to_text(run, spider_name, report)
    )
    is_fine = all(
        page.outcome in FINE_OUTCOMES and not page.still_fails for page in report.pages
    )
    return FINE if is_fine else FAILURE_FOUND


def _choose_pages(context: Context, run: Run, spider: str) -> PageChoice:
    options = context.options
    request_ids = None
    if options.url or options.request:
        arguments = [spider, options.url] if options.url else [spider]
        request_ids = frozenset(find_attempts(context, arguments))
    return PageChoice(
        request_ids=request_ids,
        callback=options.callback,
        tag=options.tag,
        only_failed=options.failed,
        limit=options.limit,
    )


def _load_spider(context: Context, name: str) -> type[Spider]:
    # Commands do not always run in the folder that Python imports from.
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    try:
        spider: type[Spider] = get_spider_loader(Settings(context.settings)).load(name)
    except KeyError as error:
        raise CommandError(f"The project has no spider named {name}") from error
    except Exception as error:
        text = f"{type(error).__name__}: {error}"
        raise CommandError(f"The spiders cannot be loaded. {text}") from error
    return spider


def run_in_event_loop(start: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Run a coroutine in the event loop that Scrapy prepared for its commands."""
    if not is_reactor_installed():
        loop = asyncio.get_event_loop_policy().get_event_loop()
        return loop.run_until_complete(start())
    if not is_asyncio_reactor_installed():
        raise CommandError("A replay needs the asyncio reactor. See TWISTED_REACTOR.")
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
        raise CommandError("The replay was interrupted.")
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
        text = "fails" if still_failing == 1 else "fail"
        notes.insert(0, f'{still_failing} of the "same" pages still {text} as before.')
    notes += [f"A connection to {target} was blocked." for target in report.blocked]
    lines += [one_line(f"Note: {note}") for note in notes]
    paragraphs = ["\n".join(lines), *_groups_text(report.pages)]
    paragraphs += _selectors_text(report.empty_selectors())
    return "\n\n".join(paragraphs)


def _groups_text(pages: list[PageResult]) -> list[str]:
    """Describe pages with the same difference together."""
    groups: dict[tuple[Outcome, str, str], list[PageResult]] = defaultdict(list)
    for page in pages:
        if page.outcome is not Outcome.SAME:
            key = (page.outcome, page.page.shown_callback, _difference(page))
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
    lines += [f"  {one_line(page.page.url)}" for page in pages[:MAX_URLS]]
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
    if page.error is not None and not page.still_fails:
        parts.append(f"it raises {shorten(page.error)}")
    before, after = comparison.n_items
    if before != after:
        parts.append(f"{before} {_plural('item', before)} before, {after} now")
    if comparison.emptied_fields:
        parts.append(f"{_names(comparison.emptied_fields)} is empty now")
    if comparison.filled_fields:
        parts.append(f"{_names(comparison.filled_fields)} has a value now")
    if other := _fields_with_other_values(comparison):
        parts.append(f"{_names(other)} has another value")
    before, after = comparison.n_requests
    if before != after:
        parts.append(f"{before} {_plural('request', before)} before, {after} now")
    elif comparison.new_requests:
        parts.append("it follows other requests")
    if page.doubts:
        parts.append(f"but {', '.join(page.doubts)}")
    if not parts:
        is_fixed = page.outcome is Outcome.FIXED
        parts.append("it raises no error now" if is_fixed else "another item class")
    return ", ".join(parts)


def _example(comparison: Comparison) -> list[str]:
    """Some values before and after."""
    lines = [
        line for pair in comparison.different_items for line in _changed_values(pair)
    ]
    lines += [f"no longer follows {text}" for text in comparison.lost_requests]
    lines += [f"now follows {text}" for text in comparison.new_requests]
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
        f"{name}: {value_text(before.get(name))} -> {value_text(after.get(name))}"
        for name in {**before, **after}
        if _json(before.get(name)) != _json(after.get(name))
    ]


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
            f"{selector.n_empty} of {selector.n_pages} "
            f"{_plural('page', selector.n_pages)} of {selector.callback}",
        ]
        for selector in selectors[:MAX_SELECTORS]
    ]
    lines = [title, columns(rows, "  ")]
    if len(selectors) > MAX_SELECTORS:
        lines.append(f"  ... and {len(selectors) - MAX_SELECTORS} more")
    return printable("\n".join(lines))


def _short_path(file: str) -> str:
    path = Path(file)
    folder = Path.cwd()
    return str(path.relative_to(folder) if path.is_relative_to(folder) else path)


def _names(names: list[str]) -> str:
    return ", ".join(f'"{name}"' for name in names)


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
                "selector": selector.place.query,
                "callback": selector.callback,
                "pages": selector.n_pages,
                "empty_pages": selector.n_empty,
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
    }
