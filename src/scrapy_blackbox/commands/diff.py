"""``scrapy blackbox diff``: compare a page that lacks a field with one that has it."""

from __future__ import annotations

import shlex
from dataclasses import asdict
from typing import Any

from scrapy_blackbox.codec import is_empty
from scrapy_blackbox.commands.common import FAILURE_FOUND, CommandError, Context
from scrapy_blackbox.commands.find import find_request
from scrapy_blackbox.diff import (
    Cause,
    Comparison,
    Example,
    Suggestion,
    compare,
    find_bad,
    find_good,
    more_bad,
    more_good,
    suggest,
)
from scrapy_blackbox.diff.outline import shorten_lines
from scrapy_blackbox.diff.scope import is_in_same_element
from scrapy_blackbox.diff.search import Place, is_crossed_out
from scrapy_blackbox.explain import gaps
from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.outcomes import BODY_TEXTS, BodyState
from scrapy_blackbox.store.runs import Run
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

# On how many other pages or items a suggested selector is tried.
MAX_TO_TRY = 20

# With these causes the bad page has a value that a selector can find.
CAUSES_WITH_VALUE = (Cause.MOVED, Cause.SAME_PLACE)


def diff(context: Context, arguments: list[str]) -> int:
    run, *earlier_runs = context.runs_from_chosen(arguments[0])
    options = context.options
    request_id, notes = _named_page(context, arguments)
    bad = find_bad(
        run,
        earlier_runs,
        field=options.field,
        callback=options.callback,
        request_id=request_id,
    )
    if bad is None:
        raise _nothing_missing(run.id, options.field, has_page=request_id is not None)
    good, is_same_item = find_good(bad, earlier_runs)
    if good is None:
        lines = [
            f'"{one_line(bad.field)}" is empty on {one_line(bad.page["url"])}, but no '
            f"saved page of {callback_text(bad.page['callback'])} has it, so there is "
            "nothing to compare with.",
            *gaps(run),
        ]
        raise CommandError("\n".join(lines))
    comparison = compare(good, bad, is_same_item=is_same_item)
    if not is_same_item:
        notes.append(
            "No earlier run has a saved page with this field for the same item, so "
            "this compares it with another item of the same callback."
        )
    suggestion = _suggest(comparison, earlier_runs)
    if options.json:
        data = _to_json(comparison) | {
            "suggestion": _suggestion_json(suggestion),
            "notes": notes,
        }
        print(json_text(data))
    else:
        paragraphs = _paragraphs(comparison, notes)
        if suggestion is not None:
            paragraphs.append(_suggestion_text(suggestion, bad))
        text = "\n\n".join(paragraphs)
        print(f"{text}\n\n{_next_step(context, arguments[0], bad)}")
    return FAILURE_FOUND


def _suggest(comparison: Comparison, earlier_runs: list[Run]) -> Suggestion | None:
    finding, bad, good = comparison.finding, comparison.bad, comparison.good
    if finding.cause not in CAUSES_WITH_VALUE or finding.bad_place is None:
        return None
    if good.neighbours and all(map(is_empty, bad.data.values())):
        # Not the field is the problem, but the loop that finds the items.
        return None
    places = (finding.good_place, finding.bad_place)
    was_old, is_old = (p is not None and is_crossed_out(p, bad.field) for p in places)
    if is_old and not was_old:
        # The site has a sale, and this is the price before.
        return None
    if (
        bad.neighbours
        and good.neighbours
        and finding.good_place is not None
        and not is_in_same_element(finding.good_place, good, finding.bad_place, bad)
    ):
        return None
    is_known = finding.has_same_value and comparison.is_same_item
    return suggest(
        finding.bad_place,
        bad,
        good.value if is_known else None,
        good.value,
        more_bad(bad, earlier_runs, MAX_TO_TRY),
        more_good(bad, MAX_TO_TRY),
    )


def _suggestion_text(suggestion: Suggestion, bad: Example) -> str:
    what = "items of the list" if suggestion.is_in_item else "saved pages"
    field = one_line(bad.field)
    lines = [f"Suggestion: {suggestion.code}"]
    if suggestion.is_in_item:
        lines[0] += "   (in the loop over the items)"
    if suggestion.n_tried == 1:
        lines.append(f'  No other page without "{field}" was there to try it on.')
    else:
        found = _share(suggestion.n_found, suggestion.n_tried)
        lines.append(
            f"  It finds a value in {found} {what} that were tried without it."
        )
    if suggestion.n_same:
        lines.append(f"  In {suggestion.n_same} it matches that of an earlier run.")
    if suggestion.n_contains:
        lines.append(
            f"  In {suggestion.n_contains} the text has the value of an earlier run, "
            "but more around it."
        )
    if suggestion.n_good:
        same = _share(suggestion.n_good_found, suggestion.n_good)
        lines.append(f"  It finds the right value in {same} that have the field.")
    if suggestion.n_good_found < suggestion.n_good:
        lines.append("  In the others it finds nothing, so keep the old one for them.")
    if not suggestion.n_same and not suggestion.n_contains:
        lines.append(
            f'  Nobody knows the right values of those without "{field}", so look at '
            "what replay finds."
        )
    return "\n".join(lines)


def _share(count: int, total: int) -> str:
    return f"all {total}" if count == total else f"{count} of {total}"


def _suggestion_json(suggestion: Suggestion | None) -> dict[str, Any] | None:
    if suggestion is None:
        return None
    data = asdict(suggestion)
    return {"code": suggestion.code, **data.pop("query"), **data}


def _named_page(context: Context, arguments: list[str]) -> tuple[str | None, list[str]]:
    """The request of the page that the user named, if there is one, with notes."""
    if len(arguments) == 1 and not context.options.request:
        return None, []
    with find_request(context, arguments) as found:
        request = found.recording.last_attempt(found.request)
        if found.recording.page(request) is None:
            raise CommandError("It has no page. Use why to see what happened.")
        return str(request["id"]), found.notes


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


def _paragraphs(comparison: Comparison, notes: list[str]) -> list[str]:
    good, bad, finding = comparison.good, comparison.bad, comparison.finding
    result = [
        f"Bad page:  {one_line(bad.page['url'])}\n"
        f"Good page: {one_line(good.page['url'])}",
        _facts(comparison),
        f"Likely cause: {_cause_text(comparison)}",
    ]
    if notes:
        result.append("\n".join(f"Note: {one_line(note)}" for note in notes))
    places = [
        f"{name} {_place_text(place)}"
        for name, place in (
            ("In the good page:", finding.good_place),
            ("In the bad page: ", finding.bad_place),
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
    headers = comparison.headers

    def cells(example: Example, title: str, header_values: list[str]) -> list[str]:
        body_size = example.page["body_size"] or 0
        return [
            example.run.id,
            str(example.page["status"]),
            size_text(body_size),
            shorten(title, 40) or "-",
            *(shorten(value, 40) or "-" for value in header_values),
            _value_cell(example),
        ]

    names = ["", "run", "status", "size", "title", *(h.name for h in headers)]
    names.append(comparison.bad.field)
    bad = ["bad page"]
    bad += cells(comparison.bad, comparison.bad_title, [h.bad for h in headers])
    good = ["good page"]
    good += cells(comparison.good, comparison.good_title, [h.good for h in headers])
    return columns([list(row) for row in zip(names, bad, good, strict=True)], "  ")


def _value_cell(example: Example) -> str:
    if example.item_class is None:
        return "(no item)"
    text = shorten(value_text(example.value), 40)
    if 0 < example.n_lacking < example.n_items:
        text += f" in {example.n_lacking} of {example.n_items} items"
    return text


def _cause_text(comparison: Comparison) -> str:
    finding, bad = comparison.finding, comparison.bad
    what = "the value" if finding.has_same_value else "a similar value"
    match finding.cause:
        case Cause.MOVED:
            return (
                f"the selector. The bad page has {what} in a new place. If that is the "
                "right one, the selector needs a change."
            )
        case Cause.SAME_PLACE:
            return (
                f"the code. The bad page has {what} at the same place, so a selector "
                "for it should still work, unless it counts elements. Look at what "
                "changed in the spider."
            )
        case Cause.IN_CODE:
            return (
                "the page needs JavaScript now. It has the value only inside of a "
                "script, and no longer in an element."
            )
        case Cause.OTHER_TEXT:
            return (
                "the site has no such value here. Its place has another text. Or the "
                "site writes the value in a new way that the spider does not know."
            )
        case Cause.GONE:
            return (
                "the data is not on the page. Its place is empty or gone, and no new "
                "place was found. The site may not have it, or load it later."
            )
        case Cause.OTHER_PAGE:
            return (
                "it is another kind of page, such as an error, a login or a check for "
                "robots, or the site was rebuilt. Open it with show --open."
            )
        case Cause.ROBOT_CHECK:
            header = next(h for h in comparison.headers if h.is_check_for_robots)
            return (
                "the site wanted to check for robots and sent another page. Its header "
                f'"{header.name}: {one_line(header.bad)}" says so. The selector may '
                "still be right."
            )
        case Cause.NOT_FOUND:
            return (
                "unknown. The value was not found in the good page itself. The spider "
                "may calculate it, or take it from another page."
            )
        case Cause.UNCLEAR_ITEM:
            return (
                "unknown. The page has several items, and it is not clear which part "
                "of it belongs to this one."
            )
        case Cause.NO_BODY:
            state = BODY_TEXTS[BodyState(bad.page["body_state"])]
            return f"unknown. The bad page was {state}."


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
        "cause": comparison.finding.cause,
        "is_same_item": comparison.is_same_item,
        "has_same_value": comparison.finding.has_same_value,
        "bad": _example_json(
            comparison.bad, comparison.bad_title, comparison.finding.bad_place
        ),
        "good": _example_json(
            comparison.good, comparison.good_title, comparison.finding.good_place
        ),
        "headers": {
            header.name: {"bad": header.bad, "good": header.good}
            for header in comparison.headers
        },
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
