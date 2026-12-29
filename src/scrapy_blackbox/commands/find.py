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
from scrapy_blackbox.explain import gaps
from scrapy_blackbox.outcomes import State
from scrapy_blackbox.redact import Redactor
from scrapy_blackbox.store.queries import Recording, Row
from scrapy_blackbox.store.reader import PageChoice, RecordingError, open_recording
from scrapy_blackbox.store.runs import Run
from scrapy_blackbox.text import one_line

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
        rows, is_same_page = recording.find(spellings)
        if not rows:
            raise _never_seen(run, earlier_runs, spellings)
        request, notes = _choose(recording, rows, is_same_page=is_same_page)
        if not is_same_page:
            notes.append(
                "No request has exactly this URL. This one differs in its query."
            )
        yield Found(recording, run, request, earlier_runs, notes)


def find_attempts(context: Context, arguments: list[str]) -> list[str]:
    """The ids of all requests for a URL, or of the one with the chosen id."""
    spider, *urls = arguments
    if context.options.url and context.options.request:
        raise CommandError("Give either a URL, or a request with --request")
    run, *earlier_runs = context.runs_from_chosen(spider)
    with open_recording(run.path) as connection:
        recording = Recording(connection)
        if not urls:
            request = recording.request(context.options.request)
            if request is None:
                raise CommandError(
                    f"No request {context.options.request} in run {run.id}"
                )
            rows = [request]
        else:
            spellings = _spellings(urls[0], _redactor(context, run))
            rows, _ = recording.find(spellings)
            if not rows:
                raise _never_seen(run, earlier_runs, spellings)
        return [recording.last_attempt(row)["id"] for row in rows]


def choose_pages(context: Context, run: Run, spider: str) -> PageChoice:
    """The pages that the options of the command ask for."""
    options = context.options
    request_ids = None
    if options.url or options.request:
        arguments = [spider, options.url] if options.url else [spider]
        request_ids = frozenset(find_attempts(context, arguments))
    return PageChoice(
        request_ids=request_ids,
        callback=options.callback,
        tag=options.tag,
        only_failed=options.failed,
        limit=options.limit,
    )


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


def _choose(
    recording: Recording, rows: list[Row], *, is_same_page: bool
) -> tuple[Row, list[str]]:
    """The one request that tells what happened, and a note about the others."""
    # For each URL the requests that it led to. Retries lead to the same one.
    by_url: dict[str, dict[str, Row]] = {}
    for row in rows:
        last = recording.last_attempt(row)
        url = row["key"] or row["url"].partition("#")[0]
        by_url.setdefault(url, {})[last["id"]] = last
    chosen: list[Row] = []
    for requests in by_url.values():
        downloaded = [r for r in requests.values() if r["state"] not in STOPPED_EARLY]
        # Many pages can link to the same one. All but the first link are dropped.
        chosen += downloaded or list(requests.values())[:1]
    if len(chosen) > 1:
        raise _several_matches(chosen, is_same_page=is_same_page)
    others = sum(map(len, by_url.values())) - 1
    if not others:
        return chosen[0], []
    word = "request" if others == 1 else "requests"
    note = f"{others} more {word} for this page never got to the download."
    return chosen[0], [note]


def _several_matches(requests: list[Row], *, is_same_page: bool) -> CommandError:
    names = ("id", "state", "http_status", "url")
    matches = [{name: row[name] for name in names} for row in requests]
    count = len(requests)
    lines = [
        f"{count} requests match. Choose one with --request:"
        if is_same_page
        else f"No request has exactly this URL. {count} differ only in their query. "
        "Choose one with --request:"
    ]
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
                _, is_same_page = Recording(connection).find(spellings)
                if is_same_page:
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
