"""``scrapy blackbox why``: explain what happened to a page."""

from __future__ import annotations

import json
import re
from dataclasses import fields
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from scrapy_blackbox.codec import is_empty
from scrapy_blackbox.commands.common import (
    FAILURE_FOUND,
    FINE,
    NOTHING_FOUND,
    Context,
    print_columns,
    print_json,
    printable,
    size_text,
)
from scrapy_blackbox.commands.find import (
    NeverSeenError,
    find_in_earlier_runs,
    find_request,
)
from scrapy_blackbox.explain import Answer, Explanation, explain, output_text
from scrapy_blackbox.outcomes import BodyState, ItemOutcome
from scrapy_blackbox.store.queries import Row

# How much of the start and the end of a long chain is printed.
FIRST_LINKS = 3
LAST_LINKS = 10

MAX_ITEMS = 5
MAX_VALUE_LENGTH = 100

BODY_TEXTS = {
    BodyState.SAVED: "saved",
    BodyState.SAMPLED_OUT: "not saved, because the page was good. See BLACKBOX_SAMPLE",
    BodyState.TOO_LARGE: "not saved, because it is too large. See BLACKBOX_MAX_BODY_KB",
    BodyState.WRONG_TYPE: (
        "not saved, because of its type. See BLACKBOX_CONTENT_TYPES"
    ),
    BodyState.BUFFER_FULL: (
        "lost, because too many pages were waiting. See BLACKBOX_BUFFER_MB"
    ),
    BodyState.CAP_REACHED: (
        "not saved, because the recording is too large. See BLACKBOX_MAX_RUN_MB"
    ),
    BodyState.OFF: "not saved, because the settings or the request asked for that",
}


def why(context: Context, arguments: list[str]) -> int:
    spider, url = arguments[0], arguments[1] if len(arguments) == 2 else None
    try:
        with find_request(context, spider, url) as found:
            recording, run, request, earlier_runs = found
            find_elsewhere = partial(find_in_earlier_runs, earlier_runs)
            explanation = explain(recording, run, request, find_elsewhere)
    except NeverSeenError as error:
        if not context.options.json:
            raise
        data = {
            "answer": Answer.NEVER_SEEN,
            "url": error.url,
            "run": error.run.id,
            "notes": error.notes,
        }
        print_json(data)
        return NOTHING_FOUND
    if context.options.json:
        print_json(_to_json(explanation, run.id))
    else:
        _print(explanation)
    return FINE if explanation.answer is Answer.WORKED else FAILURE_FOUND


def _to_json(explanation: Explanation, run_id: str) -> dict[str, Any]:
    names = [field.name for field in fields(explanation)]
    values = {name: getattr(explanation, name) for name in names}
    decoded: dict[str, Any] = _decode_columns(values)
    return {"run": run_id} | decoded


def _decode_columns(data: Any) -> Any:
    """Replace columns that hold JSON text by their data."""
    if isinstance(data, list):
        return [_decode_columns(element) for element in data]
    if not isinstance(data, dict):
        return data
    return {
        name.removesuffix("_json"): json.loads(value)
        if name.endswith("_json") and value is not None
        else _decode_columns(value)
        for name, value in data.items()
    }


def _print(explanation: Explanation) -> None:
    request = explanation.request
    print(printable(request["url"]))
    print(printable(f"Result: {explanation.summary}"))
    for note in explanation.notes:
        print(printable(f"Note: {note}"))
    print()
    _print_chain(explanation.chain)
    if len(explanation.attempts) > 1:
        print("\nAttempts:")
        print_columns([_attempt_cells(row) for row in explanation.attempts], "  ")
    _print_items(explanation.items)
    for error in explanation.errors:
        # The result shows the error of a download, which is never in the spider.
        if error["stage"] != "download":
            text = own_frames(error["traceback"]).rstrip()
            print(printable(f"\nError in the {error['stage']}:\n{text}"))
    if explanation.page is not None:
        state = BodyState(explanation.page["body_state"])
        size = size_text(explanation.page["body_size"])
        print(f"\nBody: {BODY_TEXTS[state]} ({size})")


def own_frames(traceback: str) -> str:
    """Leave out the parts of a traceback that are not in the project."""
    parts = re.split(r'^(?=  File ")', traceback, flags=re.MULTILINE)
    own = [part for part in parts[1:] if not _LIBRARY.match(part)]
    if not own:
        return traceback
    # The last part ends with the error itself.
    end = "" if own[-1] is parts[-1] else _lines_after_frame(parts[-1])
    return "".join([parts[0], *own, end])


# Scrapy and other packages, and Python itself.
_LIBRARY = re.compile(
    r'  File "[^"]*[/\\](site-packages|lib[/\\]python[\d.]+)[/\\]', re.I
)


def _lines_after_frame(part: str) -> str:
    return "".join(
        line for line in part.splitlines(keepends=True) if not line.startswith("  ")
    )


def _print_chain(chain: list[Row]) -> None:
    host = urlsplit(chain[-1]["url"]).netloc
    cells = [_link_cells(row, host, chain[-1]["run"]) for row in chain]
    hidden = len(chain) - FIRST_LINKS - LAST_LINKS
    if hidden > 1:
        more = [f"... {hidden} more", *[""] * (len(cells[0]) - 1)]
        cells[FIRST_LINKS:-LAST_LINKS] = [more]
    print_columns(cells, "  ")


def _link_cells(row: Row, host: str, run_id: str) -> list[str]:
    parts = urlsplit(row["url"])
    path = row["url"]
    if parts.netloc == host:
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    output = "" if row["n_items"] is None else output_text(row)
    if "callback_error" in (row["reasons_json"] or ""):
        output = "raised an error"
    return [
        row["kind"],
        printable(path),
        str(row["http_status"] or "-"),
        row["callback"],
        output,
        "" if row["run"] == run_id else f"in run {row['run']}",
    ]


def _attempt_cells(row: Row) -> list[str]:
    error = row["error_type"] or ""
    if row["error_text"]:
        error += f": {_shorten(row['error_text'])}"
    return [row["kind"], str(row["http_status"] or "-"), printable(error)]


def _print_items(items: list[Row]) -> None:
    # The interesting ones first.
    items = sorted(items, key=_is_fine)
    for row in items[:MAX_ITEMS]:
        number = "" if row["position"] is None else f" {row['position'] + 1}"
        reason = f". {row['reason']}" if row["reason"] else ""
        outcome = f"{row['outcome']}{reason}"
        print(printable(f"\nItem{number} ({row['item_class']}): {outcome}"))
        if _missing(row):
            print(printable(f"  missing: {', '.join(_missing(row))}"))
        for name, value in json.loads(row["data_json"] or "{}").items():
            text = "(empty)" if is_empty(value) else _shorten(_value_text(value))
            print(printable(f"  {name} = {text}"))
    if len(items) > MAX_ITEMS:
        print(f"\n... and {len(items) - MAX_ITEMS} more items. Use --json for all.")


def _is_fine(item: Row) -> bool:
    return item["outcome"] == ItemOutcome.SCRAPED and not _missing(item)


def _missing(row: Row) -> list[str]:
    missing: list[str] = json.loads(row["missing_json"])
    return missing


def _value_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _shorten(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= MAX_VALUE_LENGTH:
        return text
    return f"{text[:MAX_VALUE_LENGTH]}..."
