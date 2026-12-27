"""Finds the request that a command is about."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from scrapy_blackbox.commands.common import CommandError, Context, printable
from scrapy_blackbox.explain import gaps
from scrapy_blackbox.outcomes import State
from scrapy_blackbox.redact import Redactor
from scrapy_blackbox.store.queries import Recording, Row
from scrapy_blackbox.store.reader import RecordingError, open_recording
from scrapy_blackbox.store.runs import Run

# How many earlier runs are searched for a request.
MAX_EARLIER_RUNS = 20


class NeverSeenError(CommandError):
    """A run has no such request."""

    def __init__(self, url: str, run: Run, notes: list[str]) -> None:
        super().__init__("\n".join([f"{url}\nNever seen in run {run.id}", *notes]))
        self.url = url
        self.run = run
        self.notes = notes


@contextmanager
def find_request(
    context: Context, spider: str, url: str | None
) -> Iterator[tuple[Recording, Run, Row, list[Run]]]:
    """Open the chosen run, and find the last attempt of the chosen request.

    Also gives the earlier runs.
    """
    run, *earlier_runs = context.runs_from_chosen(spider)
    with open_recording(run.path) as connection:
        recording = Recording(connection)
        if context.options.request:
            found = recording.request(context.options.request)
            if found is None:
                raise CommandError(
                    f"No request {context.options.request} in run {run.id}"
                )
            request = recording.last_attempt(found)
        elif url is None:
            raise CommandError("Give a URL, or a request with --request")
        else:
            cleaned = _redactor(context, run).url(url)
            requests = _distinct(recording, recording.find(cleaned))
            if not requests:
                notes = gaps(run) + _earlier_sightings(earlier_runs, cleaned)
                raise NeverSeenError(cleaned, run, notes)
            if len(requests) > 1:
                raise CommandError(_list_of_matches(requests))
            (request,) = requests
        yield recording, run, request, earlier_runs


def _redactor(context: Context, run: Run) -> Redactor:
    """Removes what the recorder removed, so that a URL can be found again."""
    names = context.config.redact_params
    with_own_names = json.loads(run.row["settings_json"] or "{}")
    saved: Any = with_own_names.get("BLACKBOX_REDACT_PARAMS") or ()
    saved = saved.split(",") if isinstance(saved, str) else saved
    return Redactor(params=[*names, *map(str, saved)])


def _distinct(recording: Recording, rows: list[Row]) -> list[Row]:
    """One row for each request, however many attempts it took.

    Duplicates say nothing about the page if another request got through.
    """
    last = {row["id"]: row for row in map(recording.last_attempt, rows)}
    downloaded = [row for row in last.values() if row["state"] != State.DROPPED]
    return downloaded or list(last.values())[:1]


def _list_of_matches(requests: list[Row]) -> str:
    lines = [f"{len(requests)} requests match. Choose one with --request:"]
    for row in requests:
        status = row["http_status"] or "-"
        lines.append(
            printable(f"  {row['id']}  {row['state']}  {status}  {row['url']}")
        )
    return "\n".join(lines)


def _earlier_sightings(earlier_runs: list[Run], url: str) -> list[str]:
    for run in earlier_runs[:MAX_EARLIER_RUNS]:
        try:
            with open_recording(run.path) as connection:
                if Recording(connection).find(url):
                    return [f"An earlier run has it: --run {run.id}"]
        except RecordingError:
            continue
    return []


def find_in_earlier_runs(earlier_runs: list[Run], request_id: str) -> Row | None:
    """Find a parent that belongs to the run before a crawl was resumed."""
    for run in earlier_runs[:MAX_EARLIER_RUNS]:
        try:
            with open_recording(run.path) as connection:
                row = Recording(connection).request(request_id)
        except RecordingError:
            continue
        if row is not None:
            return row | {"run": run.id}
    return None
