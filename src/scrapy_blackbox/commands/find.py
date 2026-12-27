"""Finds the request that a command is about."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from scrapy import Request

from scrapy_blackbox.codec import decode
from scrapy_blackbox.commands.common import CommandError, Context
from scrapy_blackbox.commands.text import one_line
from scrapy_blackbox.explain import gaps
from scrapy_blackbox.outcomes import State
from scrapy_blackbox.redact import Redactor
from scrapy_blackbox.store.queries import Recording, Row
from scrapy_blackbox.store.reader import RecordingError, open_recording
from scrapy_blackbox.store.runs import Run

# How many earlier runs are searched for a request.
MAX_EARLIER_RUNS = 20

# How many matching requests are listed.
MAX_MATCHES = 20

# The page of such a request was never downloaded for it.
STOPPED_EARLY = (State.DROPPED, State.OFFSITE, State.YIELDED)


@dataclass(frozen=True, slots=True)
class Found:
    """The request, and where it was found."""

    recording: Recording
    run: Run
    request: Row
    earlier_runs: list[Run]
    notes: list[str] = field(default_factory=list)


@contextmanager
def find_request(context: Context, arguments: list[str]) -> Iterator[Found]:
    """Open the chosen run, and find the request with the chosen URL or id.

    Raises ``CommandError`` if there is not exactly one.
    """
    spider, *urls = arguments
    request_id = context.options.request
    if bool(urls) == bool(request_id):
        raise CommandError("Give either a URL, or a request with --request")
    run, *earlier_runs = context.runs_from_chosen(spider)
    with open_recording(run.path) as connection:
        recording = Recording(connection)
        if request_id:
            request = recording.request(request_id)
            if request is None:
                raise CommandError(f"No request {request_id} in run {run.id}")
            yield Found(recording, run, request, earlier_runs)
            return
        spellings = _spellings(urls[0], _redactor(context, run))
        rows = recording.find(spellings)
        if not rows:
            raise _never_seen(run, earlier_runs, spellings)
        request, notes = _choose(recording, rows)
        yield Found(recording, run, request, earlier_runs, notes)


def _spellings(url: str, redactor: Redactor) -> list[str]:
    """The ways in which a recording can hold this URL.

    Browsers show a URL in another way than Scrapy sends it.
    """
    spellings = [url]
    try:
        sent = Request(url).url
        parts = urlsplit(sent)
        host = parts.netloc.lower()
        spellings += [
            sent,
            parts._replace(netloc=host).geturl(),
            parts._replace(netloc=host, path=parts.path or "/").geturl(),
        ]
        if parts.path == "/" and not parts.query:
            spellings.append(parts._replace(netloc=host, path="").geturl())
    except ValueError:
        # It is not a complete URL, but it can still be a key.
        pass
    # Without repetitions, and in this order.
    return list(dict.fromkeys(map(redactor.url, spellings)))


def _redactor(context: Context, run: Run) -> Redactor:
    """Removes what the recorder removed, so that a URL can be found again."""
    settings = json.loads(run.row["settings_json"] or "{}")
    saved = decode(settings.get("BLACKBOX_REDACT_PARAMS")) or ()
    names = saved.split(",") if isinstance(saved, str) else map(str, saved)
    return Redactor(params=[*context.config.redact_params, *names])


def _choose(recording: Recording, rows: list[Row]) -> tuple[Row, list[str]]:
    """The one request that tells what happened, and a note about the others."""
    last = {row["id"]: row for row in map(recording.last_attempt, rows)}
    requests = list(last.values())
    downloaded = [row for row in requests if row["state"] not in STOPPED_EARLY]
    if len(downloaded) > 1:
        raise _several_matches(downloaded)
    chosen = downloaded[0] if downloaded else requests[0]
    others = len(requests) - 1
    if not others:
        return chosen, []
    if downloaded:
        note = "were not downloaded, because of this one or other rules"
    else:
        note = "were not downloaded either"
    return chosen, [f"{others} more requests for this page {note}."]


def _several_matches(requests: list[Row]) -> CommandError:
    names = ("id", "state", "http_status", "url")
    matches = [{name: row[name] for name in names} for row in requests]
    lines = [f"{len(requests)} requests match. Choose one with --request:"]
    lines += [
        one_line(f"{m['id']}  {m['state']}  {m['http_status'] or '-'}  {m['url']}")
        for m in matches[:MAX_MATCHES]
    ]
    if len(matches) > MAX_MATCHES:
        lines.append(f"... and {len(matches) - MAX_MATCHES} more")
    return CommandError("\n".join(lines), matches=matches[:MAX_MATCHES])


def _never_seen(
    run: Run, earlier_runs: list[Run], spellings: list[str]
) -> CommandError:
    notes = gaps(run)
    for earlier in earlier_runs[:MAX_EARLIER_RUNS]:
        try:
            with open_recording(earlier.path) as connection:
                if Recording(connection).find(spellings):
                    notes.append(f"An earlier run has it: --run {earlier.id}")
                    break
        except RecordingError:
            continue
    url = spellings[0]
    lines = [one_line(url), f"Never seen in run {run.id}", *notes]
    return CommandError(
        "\n".join(lines), answer="never_seen", url=url, run=run.id, notes=notes
    )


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
