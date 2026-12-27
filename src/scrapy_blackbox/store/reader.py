"""Reads recordings."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from scrapy_blackbox.codec import JsonObject
from scrapy_blackbox.pages import InlineAnswer, RecordedPage, SavedResponse
from scrapy_blackbox.redact import is_redacted
from scrapy_blackbox.responses import DOWNLOAD_ERRORS, RESPONSE_CLASSES
from scrapy_blackbox.store.schema import SCHEMA_VERSION


class RecordingError(Exception):
    """A recording is missing, damaged, or not a recording."""


PAGES = """
SELECT pages.*, bodies.data AS body, requests.method, (
    SELECT type FROM errors WHERE page_id = pages.id AND stage = 'callback'
) AS error_type
FROM pages JOIN bodies ON bodies.hash = pages.body_hash
LEFT JOIN requests ON requests.id = pages.request_id
WHERE pages.is_finished AND pages.input_callback IS NOT NULL
ORDER BY pages.id
"""

# Every attempt of a request that a callback awaited, with its page if it has one.
ATTEMPTS = """
SELECT requests.id AS attempt_id, requests.parent_id, requests.kind,
    requests.method, requests.url AS request_url, requests.fingerprint,
    requests.error_type, requests.error_text, requests.t_reached,
    pages.*, bodies.data AS body
FROM requests
LEFT JOIN pages ON pages.request_id = requests.id
LEFT JOIN bodies ON bodies.hash = pages.body_hash
WHERE requests.kind IN ('inline', 'retry', 'redirect')
ORDER BY requests.t_reached IS NULL, requests.t_reached, pages.id
"""

# Items that another middleware made are not what the callback yielded.
ITEMS = """
SELECT page_id, data_json FROM items
WHERE position IS NOT NULL AND data_json IS NOT NULL
ORDER BY page_id, position
"""


@contextmanager
def open_recording(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a recording for reading. Every problem becomes a RecordingError."""
    # Read-only mode also stops SQLite from creating a file that is missing.
    uri = f"{path.absolute().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            (version,) = connection.execute("PRAGMA user_version").fetchone()
            if version > SCHEMA_VERSION:
                raise ValueError("it was made by a newer version, so upgrade first")
            yield connection
    except (
        sqlite3.Error,
        zlib.error,
        AttributeError,
        LookupError,
        TypeError,
        ValueError,
        RecursionError,
    ) as error:
        raise RecordingError(f"Cannot read the recording {path}: {error}") from error


def load_pages(path: Path) -> list[RecordedPage]:
    """Load every page that a replay can use, in the order they arrived."""
    with open_recording(path) as connection:
        items: dict[int, list[JsonObject]] = {}
        for page_id, data in connection.execute(ITEMS):
            items.setdefault(page_id, []).append(_json_object(data))
        answers = _load_answers(connection)
        return [
            _to_page(row, items.get(row["id"], []), answers.get(row["request_id"], []))
            for row in connection.execute(PAGES)
        ]


def load_spider_args(path: Path) -> dict[str, str]:
    """The arguments of the recorded run, without their secrets."""
    with open_recording(path) as connection:
        row = connection.execute("SELECT spider_args_json FROM run").fetchone()
        text = row and row["spider_args_json"]
        return {} if text is None else _json_object(text)


def _load_answers(connection: sqlite3.Connection) -> dict[str, list[InlineAnswer]]:
    """The answers to inline requests, by the id of the request that waited."""
    awaited: list[sqlite3.Row] = []
    next_attempts: dict[str, sqlite3.Row] = {}
    for row in connection.execute(ATTEMPTS):
        if row["kind"] == "inline":
            awaited.append(row)
        else:
            next_attempts[row["parent_id"]] = row
    answers: dict[str, list[InlineAnswer]] = {}
    for first in awaited:
        last = first
        # A retry or redirect took over, so the callback got its answer.
        while last["id"] is None and last["attempt_id"] in next_attempts:
            last = next_attempts.pop(last["attempt_id"])
        answers.setdefault(first["parent_id"], []).append(_to_answer(first, last))
    return answers


def _to_answer(first: sqlite3.Row, last: sqlite3.Row) -> InlineAnswer:
    answer = InlineAnswer(first["method"], first["request_url"], first["fingerprint"])
    if last["body"] is not None and last["headers_json"] is not None:
        return replace(answer, response=_to_response(last))
    if last["id"] is not None:
        return replace(answer, problem="has no saved page")
    if last["error_type"] in DOWNLOAD_ERRORS:
        error_type, error_text = last["error_type"], last["error_text"]
        return replace(answer, error_type=error_type, error_text=error_text)
    return replace(answer, problem="has no answer in the recording")


def _to_response(row: Any) -> SavedResponse:
    if row["response_class"] not in RESPONSE_CLASSES:
        raise ValueError(f"unknown response class {row['response_class']!r}")
    return SavedResponse(
        url=row["url"],
        status=int(row["status"]),
        response_class=row["response_class"],
        headers=_json_object(row["headers_json"]),
        encoding=row["encoding"],
        body=zlib.decompress(row["body"]),
    )


def _to_page(
    row: Any, items: list[JsonObject], answers: list[InlineAnswer]
) -> RecordedPage:
    response = _to_response(row)
    hidden = [
        f"url of the awaited {answer.response.url}: redacted"
        for answer in answers
        if answer.response is not None and is_redacted(answer.response.url)
    ]
    return RecordedPage(
        url=response.url,
        status=response.status,
        response_class=response.response_class,
        headers=response.headers,
        encoding=response.encoding,
        body=response.body,
        callback=row["input_callback"],
        cb_kwargs=_json_object(row["input_kwargs_json"]),
        meta=_json_object(row["input_meta_json"]),
        items=items,
        error_type=row["error_type"],
        replay_problem=row["replay_problem"],
        losses=[*json.loads(row["losses_json"]), *hidden],
        method=row["method"] or "GET",
        answers=answers,
    )


def _json_object(text: str) -> JsonObject:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("a page has data in the wrong form")
    return data
