"""``scrapy blackbox diff``: compare a page that lacks a field with one that has it."""

from __future__ import annotations

import shlex
from typing import Any

from scrapy_blackbox.commands.common import FAILURE_FOUND, CommandError, Context
from scrapy_blackbox.commands.find import find_request
from scrapy_blackbox.diff import (
    Cause,
    Comparison,
    Example,
    compare,
    find_bad,
    find_good,
)
from scrapy_blackbox.diff.outline import shorten_lines
from scrapy_blackbox.diff.search import Place
from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.text import (
    columns,
    json_text,
    one_line,
    shorten,
    size_text,
    value_text,
    without_tags,
)

# How much of a long path is shown.
LAST_LABELS = 5


def diff(context: Context, arguments: list[str]) -> int:
    run, *earlier_runs = context.runs_from_chosen(arguments[0])
    options = context.options
    request_id = _request_id(context, arguments)
    bad = find_bad(
        run,
        earlier_runs,
        field=options.field,
        callback=options.callback,
        request_id=request_id,
    )
    if bad is None:
        raise _nothing_missing(run.id, options.field, has_page=request_id is not None)
    good, is_same_page = find_good(bad, earlier_runs)
    if good is None:
        raise CommandError(
            f'"{bad.field}" is empty on {one_line(bad.page["url"])}, but no saved page '
            f"of {callback_text(bad.page['callback'])} has it, so there is nothing to "
            "compare with."
        )
    comparison = compare(good, bad, is_same_page=is_same_page)
    if options.json:
        print(json_text(_to_json(comparison)))
    else:
        text = "\n\n".join(_paragraphs(comparison))
        print(f"{text}\n\n{_next_step(context, arguments[0], bad)}")
    return FAILURE_FOUND


def _request_id(context: Context, arguments: list[str]) -> str | None:
    """The request of the page that the user named, if there is one."""
    if len(arguments) == 1 and not context.options.request:
        return None
    with find_request(context, arguments) as found:
        request = found.recording.last_attempt(found.request)
        if found.recording.page(request) is None:
            raise CommandError("It has no page. Use why to see what happened.")
        return str(request["id"])


def _nothing_missing(run: str, field: str | None, *, has_page: bool) -> CommandError:
    where = "this page" if has_page else f"run {run}"
    if field:
        return CommandError(
            f'No item of {where} has an empty "{one_line(field)}", as far as the '
            "values were saved"
        )
    return CommandError(
        f"No required field is empty in {where}. Name another one with --field"
    )


def _paragraphs(comparison: Comparison) -> list[str]:
    good, bad = comparison.good, comparison.bad
    result = [
        f"Bad page:  {one_line(bad.page['url'])}\n"
        f"Good page: {one_line(good.page['url'])}",
        _facts(comparison),
        f"Likely cause: {_cause_text(comparison)}",
    ]
    if not comparison.is_same_page:
        result.append(
            "Note: no earlier run has the bad page with this field, so this is another "
            "page of the same callback."
        )
    places = [
        f"{name} {_place_text(place)}"
        for name, place in (
            ("In the good page:", comparison.good_place),
            ("In the bad page: ", comparison.bad_place),
        )
        if place is not None
    ]
    if places:
        result.append("\n".join(places))
    if comparison.lines:
        result.append(_structure_text(comparison))
    elif comparison.surroundings:
        result.append("The tags, ids and classes around it are the same.")
    return result


def _facts(comparison: Comparison) -> str:
    def cells(example: Example, title: str) -> list[str]:
        body_size = example.page["body_size"] or 0
        return [
            example.run.id,
            str(example.page["status"]),
            size_text(body_size),
            shorten(title, 40) or "-",
            _value_cell(example),
        ]

    names = ["", "run", "status", "size", "title", comparison.bad.field]
    bad = ["bad page", *cells(comparison.bad, comparison.bad_title)]
    good = ["good page", *cells(comparison.good, comparison.good_title)]
    return columns([list(row) for row in zip(names, bad, good, strict=True)], "  ")


def _value_cell(example: Example) -> str:
    if example.item_class is None:
        return "(no item)"
    text = shorten(value_text(example.value), 40)
    if 0 < example.n_lacking < example.n_items:
        text += f" in {example.n_lacking} of {example.n_items} items"
    return text


def _cause_text(comparison: Comparison) -> str:
    what = "the value" if comparison.has_same_value else "a similar value"
    match comparison.cause:
        case Cause.MOVED:
            return (
                f"the selector. The bad page has {what}, but in another place. If that "
                "is the right one, the selector needs a change."
            )
        case Cause.SAME_PLACE:
            what = "the value" if comparison.has_same_value else "a value"
            return (
                f"the code. The bad page has {what} at the same place, so look at "
                "what changed in the spider, or in the elements around it."
            )
        case Cause.IN_CODE:
            return (
                f"the page needs JavaScript now. It has {what} only inside of a "
                "script, and not in the elements."
            )
        case Cause.OTHER_PAGE:
            return (
                "it is another kind of page, such as an error, a login or a check for "
                "robots. Look at its status, size and title."
            )
        case Cause.GONE:
            return (
                "the data is not on the page. Neither the value nor a similar one was "
                "found, so the site may not have it, or load it later."
            )
        case Cause.NO_BODY:
            return (
                "unknown, because the bad page was not saved. BLACKBOX_BODY = "
                '"all" saves every page.'
            )
        case Cause.UNKNOWN:
            return (
                "unknown. The value was not found in the text of the good page, so the "
                "spider may calculate it."
            )


def _place_text(place: Place) -> str:
    path = place.path
    shown = [label for label in path if label not in ("html", "body", "$")] or path
    if len(shown) > LAST_LABELS:
        shown = ["...", *shown[-LAST_LABELS:]]
    path_text = shorten(" > ".join(shown), 300)
    return f"{path_text}\n                  {shorten(_quoted(place))}"


def _quoted(place: Place) -> str:
    if place.node.is_code and place.attribute is None:
        return "(inside of the code)"
    return f'"{place.shown_value}"'


def _structure_text(comparison: Comparison) -> str:
    top = one_line(comparison.surroundings[-1])
    lines = [f"What differs inside of {top}  (- good page, + bad page):"]
    for line in shorten_lines(comparison.lines):
        indent = line.text[: len(line.text) - len(line.text.lstrip())]
        mark = "   <- here" if line.is_value else ""
        lines.append(f"{line.sign} {indent}{shorten(line.text)}{mark}")
    return "\n".join(lines)


def _next_step(context: Context, spider: str, bad: Example) -> str:
    words = ["scrapy", "blackbox", "replay", spider, "--run", bad.run.id]
    words += ["--request", bad.page["request_id"]]
    for name in ("dir", "file"):
        value = getattr(context.options, name)
        words += [f"--{name}", value] if value else []
    return f"Try your code on it: {one_line(shlex.join(words))}"


def _to_json(comparison: Comparison) -> dict[str, Any]:
    return {
        "field": comparison.bad.field,
        "cause": comparison.cause,
        "is_same_page": comparison.is_same_page,
        "has_same_value": comparison.has_same_value,
        "bad": _example_json(
            comparison.bad, comparison.bad_title, comparison.bad_place
        ),
        "good": _example_json(
            comparison.good, comparison.good_title, comparison.good_place
        ),
        "surroundings": comparison.surroundings,
        "structure": [
            {"sign": line.sign, "text": line.text, "is_value": line.is_value}
            for line in comparison.lines
        ],
    }


def _example_json(example: Example, title: str, place: Place | None) -> dict[str, Any]:
    page = example.page
    return {
        "run": example.run.id,
        "request": page["request_id"],
        "url": page["url"],
        "status": page["status"],
        "size": page["body_size"],
        "title": title,
        "item_class": example.item_class,
        "value": without_tags(example.value),
        "place": None
        if place is None
        else {"path": place.path, "text": place.shown_value},
    }
