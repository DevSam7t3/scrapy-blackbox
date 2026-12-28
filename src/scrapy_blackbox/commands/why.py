"""``scrapy blackbox why``: explain what happened to a page."""

from __future__ import annotations

import json
import shlex
from dataclasses import fields, replace
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from scrapy_blackbox.codec import TYPE
from scrapy_blackbox.commands.common import FAILURE_FOUND, FINE, Context
from scrapy_blackbox.commands.find import find_in_earlier_runs, find_request
from scrapy_blackbox.commands.text import (
    columns,
    json_text,
    one_line,
    own_frames,
    printable,
    shorten,
    size_text,
    value_text,
)
from scrapy_blackbox.explain import (
    Answer,
    Explanation,
    explain,
    output_text,
)
from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.outcomes import BodyState, ItemOutcome
from scrapy_blackbox.store.queries import Row

# How much of the start and the end of a long chain is printed.
FIRST_LINKS = 3
LAST_LINKS = 10

MAX_ITEMS = 5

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
    BodyState.NOT_EXPORTED: "not in this export, and neither are its items",
}


def why(context: Context, arguments: list[str]) -> int:
    # The text is complete before anything is printed, so a damaged recording
    # cannot end the output in the middle.
    with find_request(context, arguments) as found:
        find_elsewhere = partial(find_in_earlier_runs, found.earlier_runs)
        explanation = explain(found.recording, found.run, found.request, find_elsewhere)
        explanation = replace(explanation, notes=found.notes + explanation.notes)
        if context.options.json:
            text = json_text({"run": found.run.id} | _to_json(explanation))
        else:
            text = "\n\n".join(_paragraphs(explanation))
            if _can_be_replayed(explanation.page):
                command = _replay_command(context, arguments[0], explanation)
                text += f"\nReplay: {command}"
    print(text)
    return FINE if explanation.answer is Answer.WORKED else FAILURE_FOUND


def _can_be_replayed(page: Row | None) -> bool:
    return (
        page is not None
        and page["body_state"] == BodyState.SAVED
        and page["input_callback"] is not None
        and page["replay_problem"] is None
    )


def _replay_command(context: Context, spider: str, explanation: Explanation) -> str:
    """The command that runs the current code on this page."""
    options = context.options
    words = ["scrapy", "blackbox", "replay", spider]
    if options.request:
        words += ["--request", explanation.request["id"]]
    else:
        words += ["--url", explanation.request["url"]]
    names = ("run", "dir", "file")
    for name, value in ((f"--{name}", getattr(options, name)) for name in names):
        words += [name, value] if value else []
    return one_line(shlex.join(words))


def _to_json(explanation: Explanation) -> dict[str, Any]:
    names = [field.name for field in fields(explanation)]
    values = {name: getattr(explanation, name) for name in names}
    decoded: dict[str, Any] = _decode_columns(values)
    return decoded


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


def _paragraphs(explanation: Explanation) -> list[str]:
    result = [
        explanation.request["url"],
        f"Result: {explanation.summary}",
        *(f"Note: {note}" for note in explanation.notes),
    ]
    paragraphs = ["\n".join(map(one_line, result)), _chain_text(explanation.chain)]
    if len(explanation.attempts) > 1:
        cells = [_attempt_cells(row) for row in explanation.attempts]
        paragraphs.append(f"Attempts:\n{columns(cells, '  ')}")
    # The interesting items first.
    items = sorted(explanation.items, key=_is_fine)
    paragraphs += map(_item_text, items[:MAX_ITEMS])
    if len(items) > MAX_ITEMS:
        hidden = len(items) - MAX_ITEMS
        paragraphs.append(f"... and {hidden} more items. Use --json for all.")
    for error in explanation.errors:
        # The result shows the error of a download, which is never in the spider.
        if error["stage"] != "download":
            traceback = printable(own_frames(error["traceback"])).rstrip()
            paragraphs.append(f"Error in the {one_line(error['stage'])}:\n{traceback}")
    if explanation.page is not None:
        state = BodyState(explanation.page["body_state"])
        size = size_text(explanation.page["body_size"])
        paragraphs.append(f"Body: {BODY_TEXTS[state]} ({size})")
    return paragraphs


def _chain_text(chain: list[Row]) -> str:
    host = urlsplit(chain[-1]["url"]).netloc
    cells = [_link_cells(row, host, chain[-1]["run"]) for row in chain]
    hidden = len(chain) - FIRST_LINKS - LAST_LINKS
    if hidden > 1:
        more = [f"... {hidden} more", *[""] * (len(cells[0]) - 1)]
        cells[FIRST_LINKS:-LAST_LINKS] = [more]
    return columns(cells, "  ")


def _link_cells(row: Row, host: str, run_id: str) -> list[str]:
    parts = urlsplit(row["url"])
    path = row["url"]
    if parts.netloc == host:
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return [
        row["kind"],
        path,
        str(row["http_status"] or "-"),
        callback_text(row["callback"]),
        _output_cell(row),
        "" if row["run"] == run_id else f"in run {row['run']}",
    ]


def _output_cell(row: Row) -> str:
    if "callback_error" in (row["reasons_json"] or ""):
        return "raised an error"
    # Without this, no callback ran for the page.
    return "" if row["callback_ms"] is None else output_text(row)


def _attempt_cells(row: Row) -> list[str]:
    error = row["error_type"] or ""
    if row["error_text"]:
        error += f": {shorten(row['error_text'])}"
    return [row["kind"], str(row["http_status"] or "-"), error]


def _item_text(row: Row) -> str:
    number = "" if row["position"] is None else f" {row['position'] + 1}"
    reason = f". {row['reason']}" if row["reason"] else ""
    lines = [f"Item{number} ({row['item_class']}): {row['outcome']}{reason}"]
    if missing := _missing(row):
        lines.append(f"  missing: {', '.join(missing)}")
    if row["data_json"] is None:
        lines.append("  Its values were not saved at this level.")
    data = json.loads(row["data_json"] or "{}")
    if TYPE in data:
        # The callback yielded something that is not an item.
        return one_line(f"{lines[0]} {value_text(data)}")
    final = json.loads(row["final_json"] or "{}") or data
    for name in {**data, **final}:
        before, after = value_text(data.get(name)), value_text(final.get(name))
        change = "" if before == after else f" -> {after} after the pipelines"
        lines.append(f"  {name} = {before}{change}")
    # The spaces at the start show what belongs together.
    return "\n".join(
        ("  " if line.startswith("  ") else "") + one_line(line) for line in lines
    )


def _is_fine(item: Row) -> bool:
    return item["outcome"] == ItemOutcome.SCRAPED and not _missing(item)


def _missing(row: Row) -> list[str]:
    missing: list[str] = json.loads(row["missing_json"])
    return missing
