"""Reads recordings."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path
from typing import Any

from scrapy_blackbox.codec import JsonObject
from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.pages import (
    FollowedRequest,
    InlineAnswer,
    PackedBody,
    RaisedError,
    RecordedPage,
    SavedResponse,
    followed_request,
)
from scrapy_blackbox.redact import is_redacted
from scrapy_blackbox.responses import DOWNLOAD_ERRORS, RESPONSE_CLASSES
from scrapy_blackbox.store.schema import SCHEMA_VERSION


class RecordingError(Exception):
    """A recording is missing, damaged, or not a recording."""


PAGE_TO_REPLAY = """
SELECT pages.*, bodies.data AS body, requests.method, requests.priority,
    requests.url AS request_url, requests.callback AS shown_callback,
    errors.type AS error_type, errors.message AS error_text
FROM pages JOIN bodies ON bodies.hash = pages.body_hash
LEFT JOIN requests ON requests.id = pages.request_id
LEFT JOIN errors ON errors.page_id = pages.id AND errors.stage = 'callback'
WHERE pages.id = ?
"""

# Every page that a replay can use, in the order they arrived.
REPLAYABLE = """
SELECT pages.id, pages.request_id, pages.reasons_json, requests.tags_json,
    coalesce(requests.callback, pages.input_callback) AS callback
FROM pages JOIN bodies ON bodies.hash = pages.body_hash
LEFT JOIN requests ON requests.id = pages.request_id
WHERE pages.is_finished AND pages.input_callback IS NOT NULL
ORDER BY pages.id
"""

COUNT_PARSED = "SELECT COUNT(*) FROM pages WHERE callback_ms IS NOT NULL"

# The requests that callbacks yielded.
FOLLOWED = """
SELECT parent_id, method, url, callback, fingerprint FROM requests
WHERE kind IN ('callback', 'retry') AND parent_id IS NOT NULL
ORDER BY t_yielded
"""

# Every attempt of a request that a callback awaited, in the order they were made.
ATTEMPTS = """
SELECT requests.*, pages.id AS page_id
FROM requests LEFT JOIN pages ON pages.request_id = requests.id
WHERE requests.kind IN ('inline', 'retry', 'redirect')
ORDER BY coalesce(t_yielded, t_reached, pages.t_received, 1e9), pages.id
"""

PAGE = """
SELECT pages.*, bodies.data AS body
FROM pages LEFT JOIN bodies ON bodies.hash = pages.body_hash
WHERE pages.id = ?
"""

# Items that another middleware made are not what the callback yielded.
ITEMS = """
SELECT page_id, data_json, item_class, missing_json FROM items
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


@dataclass(frozen=True, slots=True)
class PageChoice:
    """Which pages of a recording to load. Everything that is set must fit."""

    request_ids: frozenset[str] | None = None
    callback: str | None = None
    tag: str | None = None
    only_failed: bool = False
    # If there are more, failed pages come first, and then some of each callback.
    limit: int | None = None

    def select(self, rows: list[sqlite3.Row]) -> list[Any]:
        """The ids of the chosen pages, in the order of the rows."""
        chosen = [row for row in rows if self._fits(row)]
        if self.limit is not None and len(chosen) > self.limit:
            chosen = _most_useful_first(chosen)[: self.limit]
        return sorted(row["id"] for row in chosen)

    def _fits(self, row: sqlite3.Row) -> bool:
        return (
            (self.request_ids is None or row["request_id"] in self.request_ids)
            and self.callback in (None, row["callback"], callback_text(row["callback"]))
            and (self.tag is None or self.tag in json.loads(row["tags_json"] or "[]"))
            and not (self.only_failed and row["reasons_json"] == "[]")
        )


def _most_useful_first(rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    seen: Counter[tuple[bool, str]] = Counter()
    keys: dict[Any, tuple[bool, int]] = {}
    for row in rows:
        is_good = row["reasons_json"] == "[]"
        keys[row["id"]] = (is_good, seen[is_good, row["callback"]])
        seen[is_good, row["callback"]] += 1
    return sorted(rows, key=lambda row: keys[row["id"]])


ALL_PAGES = PageChoice()


def load_pages(path: Path, choice: PageChoice = ALL_PAGES) -> list[RecordedPage]:
    """Load the chosen pages that a replay can use, in the order they arrived."""
    with open_recording(path) as connection:
        items: dict[int, list[JsonObject]] = {}
        classes: dict[int, list[str]] = {}
        missing: dict[int, dict[str, set[str]]] = {}
        for page_id, data, item_class, names in connection.execute(ITEMS):
            by_class = missing.setdefault(page_id, {})
            by_class.setdefault(item_class or "", set()).update(
                json.loads(names or "[]")
            )
            items.setdefault(page_id, []).append(_json_object(data))
            if item_class is not None:
                classes.setdefault(page_id, []).append(item_class)
        followed: dict[str, list[FollowedRequest]] = {}
        for parent_id, *request in connection.execute(FOLLOWED):
            followed.setdefault(parent_id, []).append(followed_request(*request))
        answers = _load_answers(connection)
        pages = []
        for page_id in choice.select(connection.execute(REPLAYABLE).fetchall()):
            row = connection.execute(PAGE_TO_REPLAY, [page_id]).fetchone()
            page = _to_page(row, answers.get(row["request_id"], []))
            requests = followed.get(row["request_id"], [])
            # Requests are missing at the level "failures", or if a crawl was killed.
            is_complete = len(requests) == row["n_requests"]
            pages.append(
                replace(
                    page,
                    items=items.get(page_id, []),
                    item_classes=classes.get(page_id, []),
                    requests=requests if is_complete else None,
                    missing_fields={
                        item_class: sorted(names)
                        for item_class, names in missing.get(page_id, {}).items()
                        if names
                    },
                )
            )
        return pages


def count_pages(path: Path) -> tuple[int, int]:
    """How many pages a callback parsed, and how many of them can be replayed."""
    with open_recording(path) as connection:
        (n_parsed,) = connection.execute(COUNT_PARSED).fetchone()
        return n_parsed, len(connection.execute(REPLAYABLE).fetchall())


def load_spider_args(path: Path) -> dict[str, str] | None:
    """The arguments of the recorded run without their secrets, if they are known."""
    with open_recording(path) as connection:
        row = connection.execute("SELECT spider_args_json FROM run").fetchone()
        text = row and row["spider_args_json"]
        if text is None:
            return None
        arguments = _json_object(text)
        if "crawler" in arguments or not all(
            isinstance(value, str) for value in arguments.values()
        ):
            raise ValueError("it has spider arguments in the wrong form")
        return arguments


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
        attempts = [first]
        # A retry or redirect took over, so the callback got its answer.
        while attempts[-1]["page_id"] is None and attempts[-1]["id"] in next_attempts:
            attempts.append(next_attempts.pop(attempts[-1]["id"]))
        answer = _to_answer(connection, attempts)
        answers.setdefault(first["parent_id"], []).append(answer)
    return answers


def _to_answer(
    connection: sqlite3.Connection, attempts: list[sqlite3.Row]
) -> InlineAnswer:
    first, last = attempts[0], attempts[-1]
    answer = InlineAnswer(first["method"], first["url"], first["fingerprint"])
    if last["page_id"] is not None:
        page = connection.execute(PAGE, [last["page_id"]]).fetchone()
        if page["body"] is None or page["headers_json"] is None:
            return replace(answer, problem="has no saved page")
        is_redirected = any(row["kind"] == "redirect" for row in attempts)
        return replace(
            answer,
            response=_to_response(page),
            meta=_added_meta(attempts),
            final_url=last["url"] if is_redirected else None,
        )
    error_type, error_text = last["error_type"], last["error_text"]
    if error_type in DOWNLOAD_ERRORS:
        return replace(answer, error_type=error_type, error_text=error_text)
    if error_type is not None:
        problem = f"failed with {error_type}, which a replay cannot raise"
        return replace(answer, problem=problem)
    return replace(answer, problem="has no answer in the recording")


def _added_meta(attempts: list[sqlite3.Row]) -> JsonObject:
    """What Scrapy added to the meta of a request until it got its response."""
    meta: JsonObject = {}
    if attempts[-1]["latency"] is not None:
        meta["download_latency"] = attempts[-1]["latency"]
    if retries := sum(row["kind"] == "retry" for row in attempts):
        meta["retry_times"] = retries
    redirected = [
        before for before, after in pairwise(attempts) if after["kind"] == "redirect"
    ]
    if redirected:
        meta["redirect_times"] = len(redirected)
        meta["redirect_urls"] = [row["url"] for row in redirected]
        meta["redirect_reasons"] = [
            "meta refresh" if row["http_status"] == 200 else row["http_status"]
            for row in redirected
        ]
    return meta


def _to_response(row: Any) -> SavedResponse:
    if row["response_class"] not in RESPONSE_CLASSES:
        raise ValueError(f"unknown response class {row['response_class']!r}")
    return SavedResponse(
        url=row["url"],
        status=int(row["status"]),
        response_class=row["response_class"],
        headers=_json_object(row["headers_json"]),
        encoding=row["encoding"],
        body=PackedBody(row["body"]),
    )


def _to_page(row: Any, answers: list[InlineAnswer]) -> RecordedPage:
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
        items=[],
        error=RaisedError(row["error_type"], row["error_text"])
        if row["error_type"]
        else None,
        replay_problem=row["replay_problem"],
        losses=[*json.loads(row["losses_json"]), *hidden],
        request_url=row["request_url"],
        method=row["method"] or "GET",
        priority=row["priority"] or 0,
        request_id=row["request_id"],
        shown_callback=callback_text(row["shown_callback"] or row["input_callback"]),
        reasons=json.loads(row["reasons_json"] or "[]"),
        n_requests=row["n_requests"],
        answers=answers,
    )


def _json_object(text: str) -> JsonObject:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("a page has data in the wrong form")
    return data
