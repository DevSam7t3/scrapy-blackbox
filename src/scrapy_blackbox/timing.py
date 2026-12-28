"""Finds out where the time of a crawl went.

Adding up the times of all pages does not show it. Sixteen downloads run at the same
time, so sixteen seconds of them can take one second. So this looks at what was active
at each moment. While a normal callback or pipeline runs, nothing else does, and
downloads that are ready have to wait. So the code comes first, then downloads that
really ran, and then those that only waited for their turn.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from statistics import median
from typing import Any
from urllib.parse import urlsplit

from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.outcomes import Kind

# From the start to the end, in seconds
Span = tuple[float, float]

# If the pages needed this much more time than there was, they were processed in
# parallel, such as in async pipelines. Then they do not stop the downloads.
PARALLEL_FACTOR = 2

# Recordings of earlier versions do not have the start of a download. Without the time
# for the body this is it.
START_OF_DOWNLOAD = "requests.t_left - requests.latency"

REQUESTS = """
SELECT requests.id, requests.parent_id, requests.kind, requests.url, requests.callback,
    requests.t_scheduled, requests.t_reached, requests.t_left, {started} AS t_started,
    pages.id AS page_id, pages.t_received, pages.t_settled, pages.callback_ms,
    (SELECT SUM(pipeline_ms) FROM items WHERE page_id = pages.id) AS pipeline_ms
FROM requests LEFT JOIN pages ON pages.request_id = requests.id
"""

PIPELINES_WITHOUT_PAGE = """
SELECT pipeline_ms FROM items WHERE page_id IS NULL AND pipeline_ms IS NOT NULL
"""


class Stage(StrEnum):
    """The parts of the life of a request, in their order."""

    QUEUE = "queue"
    TURN = "turn"
    SERVER = "server"
    CALLBACK = "callback"
    PIPELINES = "pipelines"


@dataclass(frozen=True, slots=True)
class Times:
    """Several measured times, in seconds."""

    count: int
    median: float
    slowest: float
    total: float

    @classmethod
    def of(cls, seconds: Iterable[float]) -> Times:
        """``slowest`` is the 95th percentile, so single exceptions do not count."""
        ordered = sorted(seconds)
        if not ordered:
            return cls(0, 0.0, 0.0, 0.0)
        return cls(
            len(ordered),
            median(ordered),
            _percentile(ordered, 0.95),
            math.fsum(ordered),
        )


@dataclass(frozen=True, slots=True)
class CrawlTimes:
    """Where the time of a crawl went."""

    # From the start to the end of the crawl
    total: float
    stages: dict[Stage, Times]
    # The seconds of the crawl that each stage explains. The queue explains nothing,
    # because requests wait there for the other stages.
    explained: dict[Stage, float]
    # In these seconds nothing was active that a recording shows.
    idle: float
    # How many ran at the same time, on average
    parallel_downloads: float
    # The seconds in which a download ran, also while a page was processed
    downloading: float
    # The ones that took the most time in total come first.
    callbacks: dict[str, Times]
    domains: dict[str, Times]
    # Downloads that were tried again, and their time
    retried: Times = field(default_factory=lambda: Times.of([]))

    @property
    def is_mostly_retries(self) -> bool:
        """Whether most of the time for downloads went into failed attempts."""
        return self.retried.total > self.stages[Stage.SERVER].total / 2

    @property
    def has_waiting_requests(self) -> bool:
        """Whether more requests were ready than downloads could run."""
        waiting = self.stages[Stage.QUEUE].total + self.stages[Stage.TURN].total
        return waiting > self.stages[Stage.SERVER].total / 2

    @property
    def bottleneck(self) -> Stage | None:
        """The stage that took most of the crawl, or None if nothing did."""
        stage = max(self.explained, key=lambda each: self.explained[each])
        return stage if self.explained[stage] > self.idle else None


def measure(connection: sqlite3.Connection, total: float | None) -> CrawlTimes:
    """Read the times of a recording. ``total`` is None if the crawl never ended."""
    names = {row["name"] for row in connection.execute("PRAGMA table_info(requests)")}
    started = "requests.t_started" if "t_started" in names else START_OF_DOWNLOAD
    rows = [dict(row) for row in connection.execute(REQUESTS.format(started=started))]
    awaited = _awaited_downloads(rows)
    stages: dict[Stage, list[float]] = {stage: [] for stage in Stage}
    callbacks: dict[str, list[float]] = {}
    domains: dict[str, list[float]] = {}
    retried_ids = {row["parent_id"] for row in rows if row["kind"] == Kind.RETRY}
    retried: list[float] = []
    waiting: list[Span] = []
    downloads: list[Span] = []
    processing: list[Span] = []
    seconds_of_pages: list[float] = []
    for row in rows:
        if (queued := _span(row["t_scheduled"], row["t_reached"])) is not None:
            stages[Stage.QUEUE].append(length([queued]))
        if (download := _download(row)) is not None:
            turn = (row["t_reached"], download[0])
            waiting.append(turn)
            downloads.append(download)
            stages[Stage.TURN].append(length([turn]))
            stages[Stage.SERVER].append(length([download]))
            domains.setdefault(_domain(row["url"]), []).append(length([download]))
            if row["id"] in retried_ids:
                retried.append(length([download]))
        own_downloads = union(awaited.get(row["id"], []))
        # The time that a callback waited for its own downloads belongs to them.
        in_callback = max(0.0, (row["callback_ms"] or 0) / 1000 - length(own_downloads))
        in_pipelines = (row["pipeline_ms"] or 0) / 1000
        if row["callback_ms"] is not None:
            stages[Stage.CALLBACK].append(in_callback)
            name = callback_text(row["callback"])
            callbacks.setdefault(name, []).append(in_callback)
        if row["pipeline_ms"] is not None:
            stages[Stage.PIPELINES].append(in_pipelines)
        if (window := _span(row["t_received"], row["t_settled"])) is not None:
            own_time = subtract([window], own_downloads)
            processing += own_time
            # The items of a page also wait for each other.
            seconds_of_pages.append(min(in_callback + in_pipelines, length(own_time)))
    for (milliseconds,) in connection.execute(PIPELINES_WITHOUT_PAGE):
        stages[Stage.PIPELINES].append(milliseconds / 1000)

    times = {stage: Times.of(seconds) for stage, seconds in stages.items()}
    waiting, downloads, processing = map(union, (waiting, downloads, processing))
    active = union([*waiting, *downloads, *processing])
    if total is None:
        total = max([_last_moment(rows), *(end for _, end in active)])
    downloading = length(downloads)
    in_code = _explain_code(times, seconds_of_pages, length(processing))
    # Code that runs in parallel does not keep anything else from running.
    code = processing if in_code else []
    if not in_code:
        in_code = _explain_parallel_code(times, processing, downloads)
    return CrawlTimes(
        total=total,
        stages=times,
        explained=in_code
        | {
            Stage.SERVER: length(subtract(downloads, code)),
            Stage.TURN: length(subtract(waiting, union([*downloads, *code]))),
        },
        idle=max(0.0, total - length(active)),
        parallel_downloads=(
            times[Stage.SERVER].total / downloading if downloading else 0.0
        ),
        downloading=downloading,
        callbacks=_slowest_first(callbacks),
        domains=_slowest_first(domains),
        retried=Times.of(retried),
    )


def _explain_code(
    times: dict[Stage, Times], seconds_of_pages: list[float], busy: float
) -> dict[Stage, float]:
    """The seconds that callbacks and pipelines took from the crawl.

    Empty if several pages were processed at the same time.
    """
    if _is_parallel(seconds_of_pages, busy):
        return {}
    in_callbacks = min(times[Stage.CALLBACK].total, busy)
    # Without the time that items waited for each other
    in_pipelines = min(times[Stage.PIPELINES].total, busy - in_callbacks)
    return {Stage.CALLBACK: in_callbacks, Stage.PIPELINES: in_pipelines}


def _explain_parallel_code(
    times: dict[Stage, Times], processing: list[Span], downloads: list[Span]
) -> dict[Stage, float]:
    """The same for async code. It only counts while no download ran."""
    only_code = length(subtract(processing, downloads))
    stages = (Stage.CALLBACK, Stage.PIPELINES)
    in_code = math.fsum(times[stage].total for stage in stages)
    return {
        stage: only_code * times[stage].total / in_code if in_code else 0.0
        for stage in stages
    }


def _is_parallel(seconds_of_pages: list[float], busy: float) -> bool:
    """Whether the spider processed several pages at the same time.

    The time of an item also contains its wait for others, if a pipeline blocks. So
    the quickest pages tell best how long one takes. Those that hardly take any time,
    such as lists without items, say nothing.
    """
    if not seconds_of_pages:
        return False
    average = math.fsum(seconds_of_pages) / len(seconds_of_pages)
    relevant = sorted(each for each in seconds_of_pages if each >= average / 10)
    needed = _percentile(relevant, 0.1) * len(relevant)
    return needed > busy * PARALLEL_FACTOR


def _download(row: dict[str, Any]) -> Span | None:
    """The time in which a download really ran, with its body."""
    # Without a start it failed, and nobody knows how long it had waited before.
    start = max(row["t_started"] or 0.0, row["t_reached"] or 0.0)
    return None if row["t_reached"] is None else _span(start, row["t_left"])


def _awaited_downloads(rows: list[dict[str, Any]]) -> dict[str, list[Span]]:
    """The downloads that callbacks waited for, by the id of the callback's request."""
    by_id = {row["id"]: row for row in rows}
    found: dict[str, list[Span]] = {}
    for row in rows:
        first, seen = row, {row["id"]}
        while first["kind"] in (Kind.RETRY, Kind.REDIRECT):
            # The callback also waited for the attempts after the first one.
            before = by_id.get(first["parent_id"])
            if before is None or before["id"] in seen:
                break
            first = before
            seen.add(first["id"])
        span = _span(row["t_reached"], row["t_left"])
        if first["kind"] == Kind.INLINE and span is not None:
            found.setdefault(first["parent_id"], []).append(span)
    return found


def _domain(url: str) -> str:
    try:
        return urlsplit(url).netloc
    except ValueError:
        return url


def _last_moment(rows: list[dict[str, Any]]) -> float:
    names = ("t_scheduled", "t_reached", "t_left", "t_received", "t_settled")
    return max((row[name] or 0.0 for row in rows for name in names), default=0.0)


def _slowest_first(groups: dict[str, list[float]]) -> dict[str, Times]:
    times = {name: Times.of(seconds) for name, seconds in groups.items()}
    return dict(sorted(times.items(), key=lambda each: -each[1].total))


def _percentile(ordered: list[float], share: float) -> float:
    return ordered[max(0, math.ceil(len(ordered) * share) - 1)]


# Spans of time


def _span(start: float | None, end: float | None) -> Span | None:
    return None if start is None or end is None or end < start else (start, end)


def length(spans: Iterable[Span]) -> float:
    return math.fsum(end - start for start, end in spans)


def union(spans: Iterable[Span]) -> list[Span]:
    """The same time without overlaps, in order."""
    result: list[Span] = []
    for start, end in sorted(spans):
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], end))
        else:
            result.append((start, end))
    return result


def subtract(spans: list[Span], others: list[Span]) -> list[Span]:
    """The parts of ``spans`` in none of the others. Both must be unions."""
    result: list[Span] = []
    first = 0
    for start, end in spans:
        while first < len(others) and others[first][1] <= start:
            first += 1
        for number in range(first, len(others)):
            other_start, other_end = others[number]
            if other_start >= end:
                break
            if other_start > start:
                result.append((start, other_start))
            start = max(start, other_end)
        if start < end:
            result.append((start, end))
    return result
