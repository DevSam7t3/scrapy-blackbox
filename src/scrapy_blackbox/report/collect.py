"""Chooses what goes into a report, and reads it from the recording."""

from __future__ import annotations

import json
import shlex
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from scrapy_blackbox.codec import TYPE
from scrapy_blackbox.explain import Result, find_result, gaps
from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.outcomes import BODY_TEXTS, BodyState
from scrapy_blackbox.report.encode import for_browser, json_in_html, pack_body
from scrapy_blackbox.report.problems import (
    WITHOUT_CALLBACK,
    Tone,
    problem_title,
    tone_of,
)
from scrapy_blackbox.store.baseline import describe_drop
from scrapy_blackbox.store.item_counts import describe_few_items
from scrapy_blackbox.store.queries import Recording, Row
from scrapy_blackbox.store.reader import ALL_PAGES, PageChoice, open_recording
from scrapy_blackbox.store.runs import Run
from scrapy_blackbox.text import own_frames, printable, without_tags

MEGABYTE = 1024 * 1024

# A browser gets slow with more, and nobody reads them.
MAX_REQUESTS = 10_000

# The program, the styles, and what surrounds the parts.
RESERVED_BYTES = 80_000

# What an element for a body takes besides the body.
BODY_COST = 60

OVERVIEW = """
SELECT requests.id, requests.parent_id, requests.callback, requests.state,
    requests.kind, requests.tags_json, requests.url, {report} AS report,
    requests.is_chain_cut, requests.t_scheduled, requests.t_reached,
    requests.latency, pages.id AS page_id, pages.reasons_json, pages.is_finished,
    pages.callback_ms, pages.n_items, pages.body_hash, pages.encoding,
    pages.body_state,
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
    """What the browser gets. See ``encode.pack_body`` for the bodies."""

    data: dict[str, Any]
    bodies: dict[str, str] = field(default_factory=dict)


def collect(run: Run, options: ReportOptions) -> Contents:
    with open_recording(run.path) as connection:
        return _Collector(connection, run, options).collect()


class _Budget:
    """Fills the report with the most important things first.

    Once something does not fit, others that are as important can still be smaller. But
    less important ones must not take its place.
    """

    def __init__(self, size: int) -> None:
        self.left = size
        self._least_important: int | None = None

    def accepts(self, size: int, importance: int) -> bool:
        if self._least_important is not None and importance > self._least_important:
            return False
        if size > self.left:
            self._least_important = importance
            return False
        self.left -= size
        return True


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
        # Attempts that a retry or redirect took over from. The last one tells of them.
        self._continued = {
            row["parent_id"]
            for row in self._rows.values()
            if row["kind"] in ("retry", "redirect")
            and self._rows.get(row["parent_id"], {}).get("page_id") is None
        }
        self._parents = {
            request_id: self._find_parent(request_id) for request_id in self._rows
        }
        self._hidden_urls = {
            row["url"] for row in self._rows.values() if row["report"] == 0
        }
        self._replay = self._replay_without_hidden()
        self._chosen = self._choose()

    def collect(self) -> Contents:
        data: dict[str, Any] = {
            "run": self._describe_run(),
            "counts": self._counts(),
            "problems": [],
            "warnings": self._warnings(),
            "gaps": gaps(self._run),
            "stages": self._stages(),
            "callbacks": self._callbacks(),
            "has_bodies": self._options.has_bodies,
            # Only what the options of the command ask for.
            "is_part": self._options.choice != ALL_PAGES,
        }
        size = self._options.max_bytes - RESERVED_BYTES - len(json_in_html(data))
        data["replay"] = self._shorten_replay(size // 2)
        budget = _Budget(size - len(json_in_html(data["replay"])))

        requests: dict[str, Row] = {}
        problems: Counter[tuple[str, str]] = Counter()
        for request_id, importance in self._chosen.items():
            new = {
                name: self._describe(name)
                for name in self._way_to(request_id, requests)
            }
            # It can be there already, on the way to another one.
            entry = new.get(request_id) or requests[request_id]
            if entry["problem"] is not None:
                # Also if it does not fit, so that the numbers are right.
                problems[entry["problem"], entry["callback"]] += 1
            size_of_new = sum(len(json_in_html(each)) + 1 for each in new.values())
            if budget.accepts(size_of_new, importance):
                requests |= new
        bodies = self._add_bodies(requests, budget.left)

        data["problems"] = [
            {"title": title, "callback": callback, "count": count}
            for (title, callback), count in problems.most_common()
        ]
        data["requests"] = [requests[each] for each in self._rows if each in requests]
        pages = [entry["page"] for entry in requests.values() if entry["page"]]
        data["left_out"] = {
            "requests": self._n_wanted - sum(name in requests for name in self._chosen),
            "bodies": sum(page["is_saved"] and "body" not in page for page in pages),
            "hidden": sum(row["report"] == 0 for row in self._rows.values()),
        }
        return Contents(data, bodies)

    # What goes in

    def _choose(self) -> dict[str, int]:
        """The wanted requests with their importance. 0 is the most important."""
        choice = self._options.choice
        rows = [
            row | {"request_id": row["id"], "reasons_json": row["reasons_json"] or "[]"}
            for row in self._rows.values()
            if not (choice.only_failed and self._tone(row) is not Tone.BAD)
        ]
        # These two are decided here, because failed downloads have no page.
        fitting = replace(choice, only_failed=False, limit=None)
        wanted = set(fitting.select(rows))  # type: ignore[arg-type]
        changed = {
            page["request"]
            for page in (self._replay or {}).get("pages", ())
            if page["outcome"] != "same"
        }
        seen_callbacks: set[str] = set()
        importance: dict[str, int] = {}
        for row in self._rows.values():
            name = row["id"]
            if name not in wanted or row["report"] == 0 or name in self._continued:
                continue
            if row["report"]:
                importance[name] = 0
            elif self._tone(row) is Tone.BAD:
                importance[name] = 1
            elif name in changed:
                importance[name] = 2
            elif row["page_id"] is not None and row["callback"] not in seen_callbacks:
                # An example of a good page.
                seen_callbacks.add(row["callback"])
                importance[name] = 3
            else:
                importance[name] = 4
        if choice.limit is None:
            limit, self._n_wanted = MAX_REQUESTS, len(importance)
        else:
            limit = min(choice.limit, MAX_REQUESTS)
            self._n_wanted = min(choice.limit, len(importance))
        first = sorted(importance, key=lambda name: importance[name])[:limit]
        return {name: importance[name] for name in first}

    def _tone(self, row: Row) -> Tone:
        return tone_of(row, is_continued=row["id"] in self._continued)

    def _find_parent(self, request_id: str) -> str | None:
        """The request that led to this one, and not an earlier attempt of it."""
        parent = self._rows[request_id]["parent_id"]
        seen: set[str] = set()
        while parent in self._continued and parent not in seen:
            seen.add(parent)
            parent = self._rows.get(parent, {}).get("parent_id")
        return parent if parent in self._rows else None

    def _way_to(self, request_id: str, known: dict[str, Row]) -> list[str]:
        """This request, and the ones before it that the report does not have yet."""
        found: dict[str, None] = {}
        current: str | None = request_id
        while current is not None and current not in found and current not in known:
            found[current] = None
            current = self._parents[current]
        return list(found)

    def _add_bodies(self, requests: dict[str, Row], size: int) -> dict[str, str]:
        """Pack the bodies that fit, and note in each page which one it has."""
        budget = _Budget(size)
        names: dict[tuple[str, str | None], str] = {}
        bodies: dict[str, str] = {}
        if not self._options.has_bodies:
            return bodies
        for request_id, importance in self._chosen.items():
            row = self._rows[request_id]
            if request_id not in requests or row["body_state"] != BodyState.SAVED:
                continue
            key = (row["body_hash"], row["encoding"])
            if key not in names:
                compressed = self._recording.body(row)
                if compressed is None:
                    continue
                body = pack_body(compressed, row["encoding"])
                if not budget.accepts(len(body) + BODY_COST, importance):
                    continue
                names[key] = f"b{len(names)}"
                bodies[names[key]] = body
            requests[request_id]["page"]["body"] = names[key]
        return bodies

    def _replay_without_hidden(self) -> dict[str, Any] | None:
        """Take out what the project does not want to see in a report."""
        replay = self._options.replay
        if replay is None:
            return None
        pages = [
            page
            | {
                name: [text for text in page[name] if not self._names_hidden(text)]
                for name in ("lost_requests", "new_requests")
            }
            for page in replay["pages"]
            if self._rows.get(page["request"], {}).get("report") != 0
        ]
        counts = Counter(page["outcome"] for page in pages)
        shown: dict[str, Any] = for_browser(
            replay
            | {"pages": pages, "counts": {n: counts[n] for n in replay["counts"]}}
        )
        return shown

    def _names_hidden(self, text: str) -> bool:
        return any(word in self._hidden_urls for word in text.split())

    def _shorten_replay(self, max_size: int) -> dict[str, Any] | None:
        """Leave out old and new values of the later pages if there are too many."""
        if self._replay is None:
            return None
        budget = _Budget(max_size)
        pages = []
        for page in self._replay["pages"]:
            short = page | {"different_items": [], "is_shortened": True}
            is_important = page["outcome"] != "same"
            fits = budget.accepts(len(json_in_html(page)), 0 if is_important else 1)
            pages.append(page if fits else short)
        return self._replay | {"pages": pages}

    # One request

    def _describe(self, request_id: str) -> Row:
        row = self._rows[request_id]
        parent = self._parents[request_id]
        if row["report"] == 0:
            # The user does not want to see it here. Its place in the way stays.
            return _hidden(request_id, parent)
        request = self._recording.request(request_id)
        assert request is not None
        result = find_result(self._recording, self._run, request)
        tone = self._tone(row)
        is_support = request["callback"] == WITHOUT_CALLBACK
        host = urlsplit(request["url"]).netloc
        entry = {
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
            # The page that awaited it tells about it.
            "problem": problem_title(result)
            if tone is Tone.BAD and not is_support
            else None,
            "notes": [n for n in result.notes if not self._names_hidden(n)],
            "way_note": self._way_note(row, parent),
            # It is not a page of its own.
            "is_minor": is_support,
            "tags": json.loads(request["tags_json"] or "[]"),
            "note": request["note"],
            # A single one says nothing new.
            "attempts": [
                _attempt(each)
                for each in result.attempts
                if len(result.attempts) > 1 and self._rows[each["id"]]["report"] != 0
            ],
            "page": _page(result),
            "items": [_item(each) for each in result.items],
            "errors": _errors(result.errors),
            "timing": _timing(row),
            "details": _details(request, result.page),
            "command": self._replay_command(result),
        }
        return for_browser(entry)  # type: ignore[no-any-return]

    def _way_note(self, row: Row, parent: str | None) -> str | None:
        """Why the way does not begin at a start request, if that is so."""
        if row["is_chain_cut"]:
            return "The way is longer. Its older part was not saved."
        if parent is None and row["parent_id"] is not None:
            return (
                "This is not the start. The request before it is not in this "
                "recording, for example because the crawl was resumed."
            )
        return None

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

    # The whole run

    def _warnings(self) -> list[dict[str, str]]:
        """What the crawl warned about when it ended."""
        few = [describe_few_items(*each) for each in self._run.few_items()]
        lost = [describe_drop(*each) for each in self._run.drops()]
        return [
            *({"title": "Items are missing", "text": text} for text in few),
            *({"title": "A field got lost", "text": text} for text in lost),
        ]

    def _describe_run(self) -> dict[str, Any]:
        row = self._run.row
        duration = self._run.duration
        arguments = json.loads(row.get("spider_args_json") or "null") or {}
        command = ["scrapy", "blackbox", "replay", self._spider, "--run", self._run.id]
        description = {
            "id": self._run.id,
            "spider": self._spider,
            "status": self._run.status,
            "finish_reason": row.get("finish_reason"),
            "started_at": row.get("started_at"),
            "seconds": None if duration is None else duration.total_seconds(),
            "arguments": without_tags(arguments),
            "git_commit": row.get("git_commit"),
            "versions": {
                "Scrapy": row.get("scrapy_version"),
                "Python": row.get("python_version"),
                "scrapy-blackbox": row.get("blackbox_version"),
            },
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "replay_all": shlex.join(command),
        }
        return for_browser(description)  # type: ignore[no-any-return]

    def _pages(self) -> Iterator[tuple[Row, Tone]]:
        """What people would call a page, with how it went."""
        is_part = self._options.choice != ALL_PAGES
        for row in self._rows.values():
            tone = self._tone(row)
            is_page = row["callback"] != WITHOUT_CALLBACK and tone is not Tone.SKIPPED
            is_wanted = not is_part or row["id"] in self._chosen
            if is_page and is_wanted and row["id"] not in self._continued:
                yield row, tone

    def _counts(self) -> dict[str, int]:
        tones = Counter(tone for _, tone in self._pages())
        stats = json.loads(self._run.row.get("stats_json") or "{}")
        # Good ones that the level "failures" does not save.
        only_counted = (
            0
            if self._options.choice != ALL_PAGES
            else stats.get("blackbox/requests_only_counted", 0)
        )
        return {
            "pages": tones.total() + only_counted,
            "failed": tones[Tone.BAD],
            "open": tones[Tone.OPEN],
            "items": sum(row["n_items"] or 0 for row, _ in self._pages()),
            "skipped": sum(
                self._tone(row) is Tone.SKIPPED for row in self._rows.values()
            ),
        }

    def _stages(self) -> dict[str, float]:
        """The average milliseconds of a page in each stage."""
        times: dict[str, list[float]] = {}
        for row, _ in self._pages():
            for name, ms in _timing(row).items():
                times.setdefault(name, []).append(ms)
        return {name: round(sum(all_) / len(all_), 1) for name, all_ in times.items()}

    def _callbacks(self) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for row, tone in self._pages():
            name = callback_text(row["callback"])
            entry = found.setdefault(name, {"pages": 0, "failed": 0, "items": 0})
            entry["pages"] += 1
            entry["failed"] += tone is Tone.BAD
            entry["items"] += row["n_items"] or 0
        ordered = sorted(found.items(), key=lambda each: -each[1]["pages"])
        return [{"name": name, **entry} for name, entry in ordered]


def _timing(row: Row) -> dict[str, float]:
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
        "size": page["body_size"],
        "is_saved": state is BodyState.SAVED,
        "body_text": BODY_TEXTS[state],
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
        name: value
        for name, value in after.items()
        # As text, because NaN is never equal to itself.
        if name not in before or json.dumps(value) != json.dumps(before[name])
    }
    changed |= {name: None for name in before if name not in after}
    return without_tags(changed) or None


def _errors(rows: Iterable[Row]) -> list[dict[str, Any]]:
    """The errors in code. That of a download only has frames of libraries."""
    return [
        {
            "stage": row["stage"],
            "traceback": printable(own_frames(row["traceback"] or "")).rstrip(),
        }
        for row in rows
        if row["stage"] != "download"
    ]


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
