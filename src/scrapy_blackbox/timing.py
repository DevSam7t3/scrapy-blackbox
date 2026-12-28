"""Finds out where the time of a crawl went.

Adding up the times of all pages does not show it. Sixteen downloads run at the same
time, so sixteen seconds of them can take one second. But while a normal callback or
pipeline runs, nothing else does, and downloads that are ready have to wait. So the
downloads only count for the time in which no page was processed.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.outcomes import Kind

# From the start to the end, in seconds
Span = tuple[float, float]

# If the pages needed this much more time than there was, they were processed in
# parallel, such as in async pipelines. Then they do not stop the downloads.
PARALLEL_FACTOR = 2

REQUESTS = """
SELECT requests.id, requests.parent_id, requests.kind, requests.url, requests.callback,
    requests.t_scheduled, requests.t_reached, requests.t_left, requests.latency,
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
            _percentile(ordered, 0.5),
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
    # How many the servers answered at the same time, on average
    parallel_downloads: float
    # The ones that took the most time in total come first.
    callbacks: dict[str, Times]
    domains: dict[str, Times]
    # Downloads that were tried again, and their time
    retried: Times = field(default_factory=lambda: Times.of([]))

    @property
    def is_mostly_retries(self) -> bool:
        """Whether most of the time for downloads went into failed attempts."""
        downloads = self.stages[Stage.TURN].total + self.stages[Stage.SERVER].total
        return self.retried.total > downloads / 2

    @property
    def bottleneck(self) -> Stage | None:
        """The stage that took most of the crawl, or None if nothing did."""
        stage = max(self.explained, key=lambda each: self.explained[each])
        return stage if self.explained[stage] > self.idle else None


def measure(connection: sqlite3.Connection, total: float | None) -> CrawlTimes:
    """Read the times of a recording. ``total`` is None if the crawl never ended."""
    rows = [dict(row) for row in connection.execute(REQUESTS)]
    awaited = _awaited_downloads(rows)
    stages: dict[Stage, list[float]] = {stage: [] for stage in Stage}
    callbacks: dict[str, list[float]] = {}
    domains: dict[str, list[float]] = {}
    retried_ids = {row["parent_id"] for row in rows if row["kind"] == Kind.RETRY}
    retried: list[float] = []
    downloads: list[Span] = []
    processing: list[Span] = []
    seconds_of_pages: list[float] = []
    for row in rows:
        if row["t_scheduled"] is not None and row["t_reached"] is not None:
            stages[Stage.QUEUE].append(max(0.0, row["t_reached"] - row["t_scheduled"]))
        if (download := _span(row["t_reached"], row["t_left"])) is not None:
            downloads.append(download)
            seconds = download[1] - download[0]
            # A download that failed has no latency.
            server = seconds if row["latency"] is None else min(row["latency"], seconds)
            stages[Stage.TURN].append(seconds - server)
            stages[Stage.SERVER].append(server)
            domains.setdefault(urlsplit(row["url"]).netloc, []).append(server)
            if row["id"] in retried_ids:
                retried.append(seconds)
        window = _span(row["t_received"], row["t_settled"])
        own_downloads = union(awaited.get(row["id"], []))
        if window is not None:
            processing += subtract([window], own_downloads)
            in_code = (row["callback_ms"] or 0.0) + (row["pipeline_ms"] or 0.0)
            seconds_of_pages.append(max(0.0, in_code / 1000 - length(own_downloads)))
        if row["callback_ms"] is not None:
            # The time that it waited for its own downloads belongs to them.
            seconds = max(0.0, row["callback_ms"] / 1000 - length(own_downloads))
            stages[Stage.CALLBACK].append(seconds)
            name = callback_text(row["callback"])
            callbacks.setdefault(name, []).append(seconds)
        if row["pipeline_ms"] is not None:
            stages[Stage.PIPELINES].append(row["pipeline_ms"] / 1000)
    for (milliseconds,) in connection.execute(PIPELINES_WITHOUT_PAGE):
        stages[Stage.PIPELINES].append(milliseconds / 1000)

    times = {stage: Times.of(seconds) for stage, seconds in stages.items()}
    downloads, processing = union(downloads), union(processing)
    active = union([*downloads, *processing])
    if total is None:
        total = max([_last_moment(rows), *(end for _, end in active)])
    seconds_downloading = length(downloads)
    return CrawlTimes(
        total=total,
        stages=times,
        explained=_explain(
            times,
            downloads,
            processing,
            is_parallel=_is_parallel(seconds_of_pages, length(processing)),
        ),
        idle=max(0.0, total - length(active)),
        parallel_downloads=(
            times[Stage.SERVER].total / seconds_downloading
            if seconds_downloading
            else 0.0
        ),
        callbacks=_slowest_first(callbacks),
        domains=_slowest_first(domains),
        retried=Times.of(retried),
    )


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


def _explain(
    times: dict[Stage, Times],
    downloads: list[Span],
    processing: list[Span],
    *,
    is_parallel: bool,
) -> dict[Stage, float]:
    """Divide the time of the crawl among the stages. The spans are unions."""
    in_code = times[Stage.CALLBACK].total + times[Stage.PIPELINES].total
    in_downloads = times[Stage.TURN].total + times[Stage.SERVER].total
    if not is_parallel:
        busy = length(processing)
        in_callbacks = min(times[Stage.CALLBACK].total, busy)
        explained = {
            Stage.CALLBACK: in_callbacks,
            # Without the time that items waited for each other
            Stage.PIPELINES: min(times[Stage.PIPELINES].total, busy - in_callbacks),
        }
        for_downloads = length(subtract(downloads, processing))
    else:
        # Both ran at the same time, so the one with more work counts more.
        all_active = length(union([*downloads, *processing]))
        share = all_active / (in_code + in_downloads)
        explained = {
            stage: times[stage].total * share
            for stage in (Stage.CALLBACK, Stage.PIPELINES)
        }
        for_downloads = in_downloads * share
    for stage in (Stage.TURN, Stage.SERVER):
        part = times[stage].total / in_downloads if in_downloads else 0.0
        explained[stage] = for_downloads * part
    return explained


def _awaited_downloads(rows: list[dict[str, Any]]) -> dict[str, list[Span]]:
    """The downloads that callbacks waited for, by the id of the callback's request."""
    found: dict[str, list[Span]] = {}
    for row in rows:
        span = _span(row["t_reached"], row["t_left"])
        if row["kind"] == Kind.INLINE and span is not None:
            found.setdefault(row["parent_id"], []).append(span)
    return found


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
        for other_start, other_end in others[first:]:
            if other_start >= end:
                break
            if other_start > start:
                result.append((start, other_start))
            start = max(start, other_end)
        if start < end:
            result.append((start, end))
    return result
