"""Chooses what goes into a report, and reads it from the recording."""

from __future__ import annotations

import json
import shlex
import sqlite3
from base64 import b64encode
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from scrapy_blackbox.codec import TYPE
from scrapy_blackbox.explain import Result, find_result, gaps
from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.outcomes import BODY_TEXTS, BodyState
from scrapy_blackbox.report.problems import (
    Tone,
    is_awaited_or_internal,
    is_failure,
    problem_title,
    tone_of,
)
from scrapy_blackbox.store.baseline import describe_drop
from scrapy_blackbox.store.queries import Recording, Row
from scrapy_blackbox.store.reader import ALL_PAGES, PageChoice, open_recording
from scrapy_blackbox.store.runs import Run
from scrapy_blackbox.text import own_frames, printable, without_tags

MEGABYTE = 1024 * 1024

# A browser gets slow with more, and nobody reads them.
MAX_REQUESTS = 10_000

# Everything else of a report, such as its program, takes about this much.
RESERVED_BYTES = 200_000

OVERVIEW = """
SELECT requests.id, requests.parent_id, requests.callback, requests.state,
    requests.kind, requests.tags_json, {report} AS report,
    requests.t_scheduled, requests.t_reached, requests.latency,
    pages.reasons_json, pages.callback_ms, pages.n_items,
    (SELECT SUM(pipeline_ms) FROM items WHERE page_id = pages.id) AS pipeline_ms
FROM requests LEFT JOIN pages ON pages.request_id = requests.id
GROUP BY requests.id
ORDER BY coalesce(requests.t_yielded, requests.t_scheduled, requests.t_reached)
"""


@dataclass(frozen=True, slots=True)
class ReportOptions:
    choice: PageChoice = ALL_PAGES
    has_bodies: bool = True
    max_bytes: int = 25 * MEGABYTE
    # The JSON form of a replay of the same run, if there is one.
    replay: dict[str, Any] | None = None


@dataclass(slots=True)
class Contents:
    """What the browser gets. The bodies are compressed and in Base64."""

    data: dict[str, Any]
    bodies: dict[str, str] = field(default_factory=dict)


def collect(run: Run, options: ReportOptions) -> Contents:
    with open_recording(run.path) as connection:
        return _Collector(connection, run, options).collect()


class _Collector:
    def __init__(
        self, connection: sqlite3.Connection, run: Run, options: ReportOptions
    ) -> None:
        self._recording = Recording(connection)
        self._run = run
        self._options = options
        columns = connection.execute("PRAGMA table_info(requests)")
        names = {row["name"] for row in columns}
        # Recordings of earlier versions do not have this column.
        report = "requests.report" if "report" in names else "NULL"
        rows = connection.execute(OVERVIEW.format(report=report)).fetchall()
        self._rows = {row["id"]: dict(row) for row in rows}
        self._continued = {
            row["parent_id"]
            for row in self._rows.values()
            if row["kind"] in ("retry", "redirect")
            and self._rows.get(row["parent_id"], {}).get("reasons_json") is None
        }
        changed = (options.replay or {}).get("pages", ())
        self._changed = {p["request"] for p in changed if p["outcome"] != "same"}

    def collect(self) -> Contents:
        importance = self._choose()
        chosen = list(importance)
        least_important = max(importance.values(), default=0)
        budget = self._options.max_bytes - RESERVED_BYTES
        requests: dict[str, Row] = {}
        problems: Counter[tuple[str, str]] = Counter()
        for request_id in chosen:
            if importance[request_id] > least_important:
                break
            for each in (*self._parents_of(request_id), request_id):
                if each in requests:
                    continue
                entry = self._describe(each)
                size = len(json.dumps(entry))
                if size > budget:
                    # Others that are as important can be smaller. But less important
                    # ones must not take the place of this one.
                    least_important = importance[request_id]
                    break
                budget -= size
                requests[each] = entry
                if entry["problem"] is not None:
                    problems[entry["problem"], entry["callback"]] += 1
        bodies = self._bodies(chosen, requests, budget)
        in_order = [requests[each] for each in self._rows if each in requests]
        return Contents(
            {
                "run": self._describe_run(),
                "counts": self._counts(),
                "problems": [
                    {"title": title, "callback": callback, "count": count}
                    for (title, callback), count in problems.most_common()
                ],
                "warnings": [describe_drop(*each) for each in self._run.drops()],
                "gaps": gaps(self._run),
                "stages": self._stages(),
                "callbacks": self._callbacks(),
                "left_out": self._left_out(chosen, requests, bodies),
                "requests": in_order,
                "replay": self._options.replay,
            },
            bodies,
        )

    # What goes in

    def _choose(self) -> dict[str, int]:
        """The chosen requests, the most important ones first. 0 is the most."""
        rows = [
            row | {"request_id": row["id"], "reasons_json": row["reasons_json"] or "[]"}
            for row in self._rows.values()
        ]
        choice = self._options.choice
        if choice.only_failed:
            rows = [row for row in rows if self._is_failure(self._rows[row["id"]])]
            choice = PageChoice(choice.request_ids, choice.callback, choice.tag)
        wanted = set(choice.select(rows))  # type: ignore[arg-type]
        seen_callbacks: set[str] = set()

        def importance(row: Row) -> int:
            if row["report"]:
                return 0
            if self._is_failure(row):
                return 1
            if row["id"] in self._changed:
                return 2
            is_page = row["reasons_json"] is not None
            if is_page and row["callback"] not in seen_callbacks:
                seen_callbacks.add(row["callback"])
                return 3
            return 4

        allowed = [
            row
            for row in self._rows.values()
            if row["id"] in wanted
            and row["report"] != 0
            # The last attempt tells about the earlier ones.
            and row["id"] not in self._continued
        ]
        # Sorted once, so that the first good page of each callback is known.
        keys = {row["id"]: importance(row) for row in allowed}
        first = sorted(keys, key=lambda each: keys[each])[:MAX_REQUESTS]
        return {each: keys[each] for each in first}

    def _is_failure(self, row: Row) -> bool:
        is_continued = row["id"] in self._continued
        return is_failure(row["state"], row["reasons_json"], is_continued=is_continued)

    def _parents_of(self, request_id: str) -> list[str]:
        """The way from the start to a request, without the request itself."""
        found: list[str] = []
        current = self._parent_of(request_id)
        while current is not None and current not in found:
            found.append(current)
            current = self._parent_of(current)
        return found[::-1]

    def _parent_of(self, request_id: str) -> str | None:
        """The request that led to this one, and not an earlier attempt of it."""
        parent = self._rows[request_id]["parent_id"]
        seen: set[str] = set()
        while parent in self._continued and parent not in seen:
            seen.add(parent)
            parent = self._rows.get(parent, {}).get("parent_id")
        return parent if parent in self._rows else None

    def _bodies(
        self, chosen: list[str], requests: dict[str, Row], budget: int
    ) -> dict[str, str]:
        bodies: dict[str, str] = {}
        if not self._options.has_bodies:
            return bodies
        for request_id in chosen:
            page = requests.get(request_id, {}).get("page")
            if page is None:
                continue
            row = {"body_hash": page.pop("hash", None)}
            name = row["body_hash"]
            if name is None:
                continue
            if name not in bodies:
                data = self._recording.body(row)
                if data is None or len(data) * 4 // 3 > budget:
                    continue
                bodies[name] = b64encode(data).decode("ascii")
                budget -= len(bodies[name])
            page["body"] = name
        return bodies

    def _left_out(
        self, chosen: list[str], requests: dict[str, Row], bodies: dict[str, str]
    ) -> dict[str, int]:
        pages = [entry["page"] for entry in requests.values() if entry["page"]]
        for page in pages:
            page.pop("hash", None)
        saved = sum(page["is_saved"] and "body" not in page for page in pages)
        return {
            "requests": len(self._rows) - len(self._continued) - len(requests),
            "bodies": saved,
            "hidden": sum(row["report"] == 0 for row in self._rows.values()),
        }

    # One request

    def _describe(self, request_id: str) -> Row:
        row = self._rows[request_id]
        request = self._recording.request(request_id)
        assert request is not None
        parent = self._parent_of(request_id)
        if row["report"] == 0:
            # The user does not want to see it here. Its place in the way stays.
            return _hidden(request_id, parent)
        result = find_result(self._recording, self._run, request)
        tone = tone_of(result)
        is_support = is_awaited_or_internal(request["callback"])
        host = urlsplit(request["url"]).netloc
        return {
            "id": request_id,
            "parent": parent,
            "url": request["url"],
            "key": request["key"],
            "host": host,
            "method": request["method"],
            "callback": callback_text(request["callback"] or ""),
            "kind": request["kind"],
            "status": request["http_status"],
            "tone": tone,
            "answer": result.answer,
            "summary": printable(result.summary),
            "problem": problem_title(result) if tone is Tone.BAD else None,
            "notes": result.notes,
            # It is not a page of its own.
            "is_minor": is_support,
            "tags": json.loads(request["tags_json"] or "[]"),
            "note": request["note"],
            # A single one says nothing new.
            "attempts": [_attempt(each) for each in result.attempts]
            if len(result.attempts) > 1
            else [],
            "page": _page(result),
            "items": [_item(each) for each in result.items],
            "errors": [_error(each) for each in result.errors],
            "timing": self._timing(row),
            "details": _details(request, result.page),
            "command": self._replay_command(result),
        }

    def _replay_command(self, result: Result) -> str | None:
        page = result.page
        can_replay = (
            page is not None
            and page["input_callback"] is not None
            and page["body_state"] == BodyState.SAVED
            and page["replay_problem"] is None
        )
        if not can_replay:
            return None
        words = ["scrapy", "blackbox", "replay", self._spider]
        words += ["--run", self._run.id, "--request", result.request["id"]]
        return shlex.join(words)

    @property
    def _spider(self) -> str:
        return str(self._run.row.get("spider"))

    def _timing(self, row: Row) -> dict[str, float]:
        """Milliseconds in each stage, as far as they are known."""
        waiting = None
        if row["t_scheduled"] is not None and row["t_reached"] is not None:
            waiting = max(0.0, row["t_reached"] - row["t_scheduled"]) * 1000
        stages = {
            "waiting": waiting,
            "download": None if row["latency"] is None else row["latency"] * 1000,
            "callback": row["callback_ms"],
            "pipelines": row["pipeline_ms"],
        }
        return {name: round(ms, 1) for name, ms in stages.items() if ms is not None}

    # The whole run

    def _describe_run(self) -> dict[str, Any]:
        row = self._run.row
        return {
            "id": self._run.id,
            "spider": self._spider,
            "status": self._run.status,
            "finish_reason": row.get("finish_reason"),
            "started_at": row.get("started_at"),
            "seconds": self._run.duration and self._run.duration.total_seconds(),
            "arguments": without_tags(json.loads(row.get("spider_args_json") or "{}")),
            "git_commit": row.get("git_commit"),
            "versions": {
                "Scrapy": row.get("scrapy_version"),
                "Python": row.get("python_version"),
                "scrapy-blackbox": row.get("blackbox_version"),
            },
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "replay_all": shlex.join(["scrapy", "blackbox", "replay", self._spider]),
        }

    def _is_page(self, row: Row) -> bool:
        """Whether people would count it: a page for a callback of the spider."""
        is_skipped = row["state"] in ("dropped", "offsite", "yielded")
        return not (
            is_awaited_or_internal(row["callback"])
            or row["id"] in self._continued
            or is_skipped
        )

    def _counts(self) -> dict[str, int]:
        pages = [row for row in self._rows.values() if self._is_page(row)]
        stats = json.loads(self._run.row.get("stats_json") or "{}")
        only_counted = stats.get("blackbox/requests_only_counted", 0)
        skipped = ("dropped", "offsite", "yielded")
        return {
            "pages": len(pages) + only_counted,
            "failed": sum(map(self._is_failure, pages)),
            "items": self._recording.count("items"),
            "skipped": sum(row["state"] in skipped for row in self._rows.values()),
            "requests": len(self._rows) + only_counted,
        }

    def _stages(self) -> dict[str, float]:
        """The average milliseconds of a page in each stage."""
        totals: Counter[str] = Counter()
        numbers: Counter[str] = Counter()
        for row in filter(self._is_page, self._rows.values()):
            for name, ms in self._timing(row).items():
                totals[name] += ms  # type: ignore[assignment]
                numbers[name] += 1
        return {name: round(totals[name] / numbers[name], 1) for name in totals}

    def _callbacks(self) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for row in filter(self._is_page, self._rows.values()):
            name = callback_text(row["callback"])
            entry = found.setdefault(name, {"pages": 0, "failed": 0, "items": 0})
            entry["pages"] += 1
            entry["failed"] += self._is_failure(row)
            entry["items"] += row["n_items"] or 0
        return [
            {"name": name, **entry}
            for name, entry in sorted(found.items(), key=lambda e: -e[1]["pages"])
        ]


def _hidden(request_id: str, parent: str | None) -> Row:
    return {
        "id": request_id,
        "parent": parent,
        "is_hidden": True,
        "is_minor": True,
        "url": "",
        "host": "",
        "callback": "",
        "tone": Tone.GOOD,
        "summary": "hidden, because the project asked for that",
        "problem": None,
        "page": None,
        "items": [],
        "tags": [],
    }


def _attempt(row: Row) -> dict[str, Any]:
    error = f"{row['error_type']}: {row['error_text']}" if row["error_type"] else None
    return {
        "id": row["id"],
        "kind": row["kind"],
        "url": row["url"],
        "status": row["http_status"],
        "error": error,
    }


def _page(result: Result) -> dict[str, Any] | None:
    page = result.page
    if page is None:
        return None
    state = BodyState(page["body_state"])
    return {
        "url": page["url"],
        "status": page["status"],
        "type": page["response_class"],
        "encoding": page["encoding"],
        "size": page["body_size"],
        "is_saved": state is BodyState.SAVED,
        "body_text": BODY_TEXTS[state],
        "hash": page["body_hash"] if state is BodyState.SAVED else None,
        "n_items": page["n_items"],
        "n_requests": page["n_requests"],
    }


def _item(row: Row) -> dict[str, Any]:
    data = json.loads(row["data_json"] or "null")
    final = json.loads(row["final_json"] or "null")
    if isinstance(data, dict) and TYPE in data:
        # The callback yielded something that is not an item.
        data = {"(value)": data}
    return {
        "class": row["item_class"],
        "outcome": row["outcome"],
        "reason": row["reason"],
        "missing": json.loads(row["missing_json"] or "[]"),
        "values": without_tags(data),
        # Only what the pipelines changed.
        "final": _changes(data, final),
    }


def _changes(before: Any, after: Any) -> dict[str, Any] | None:
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    changed = {
        name: value for name, value in after.items() if value != before.get(name)
    }
    changed |= {name: None for name in before if name not in after}
    return without_tags(changed) or None


def _error(row: Row) -> dict[str, Any]:
    return {
        "stage": row["stage"],
        "type": row["type"],
        "message": row["message"],
        "traceback": printable(own_frames(row["traceback"] or "")).rstrip(),
    }


def _details(request: Row, page: Row | None) -> dict[str, Any]:
    """What only few people need, and only sometimes."""
    source = page or {}
    values = {
        "Response headers": source.get("headers_json"),
        "Request headers": request["headers_json"],
        "Callback arguments": source.get("input_kwargs_json")
        or request["cb_kwargs_json"],
        "Meta": source.get("input_meta_json") or request["meta_json"],
    }
    found = {
        name: without_tags(json.loads(text)) for name, text in values.items() if text
    }
    found["Request"] = {
        name: value
        for name, value in {
            "Id": request["id"],
            "Kind": request["kind"],
            "Depth": request["depth"],
            "Priority": request["priority"],
            "Errback": request["errback"],
            "Fingerprint": request["fingerprint"],
            "Level": request["record_level"],
        }.items()
        if value is not None
    }
    return {name: values for name, values in found.items() if values}
