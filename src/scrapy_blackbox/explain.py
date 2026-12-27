"""Works out what happened to a request, from what a recording says."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlsplit

from scrapy_blackbox.limits import DESCRIPTIONS, LimitStep
from scrapy_blackbox.outcomes import ItemOutcome, Kind, Reason, State
from scrapy_blackbox.store.queries import Recording, Row
from scrapy_blackbox.store.runs import Run, Status


class Answer(StrEnum):
    """What happened, as one word."""

    NEVER_SEEN = "never_seen"
    FILTERED = "filtered"
    OFFSITE = "offsite"
    DUPLICATE = "duplicate"
    IGNORED = "ignored"
    NOT_DOWNLOADED = "not_downloaded"
    DOWNLOAD_FAILED = "download_failed"
    STATUS_REJECTED = "status_rejected"
    CALLBACK_ERROR = "callback_error"
    MIDDLEWARE_ERROR = "middleware_error"
    UNFINISHED = "unfinished"
    NOTHING_YIELDED = "nothing_yielded"
    ITEM_LOST = "item_lost"
    MISSING_FIELD = "missing_field"
    # The recording does not say.
    UNKNOWN = "unknown"
    WORKED = "worked"


@dataclass(frozen=True, slots=True)
class Explanation:
    """The answer, and everything that supports it."""

    answer: Answer
    summary: str
    # The last attempt, after all retries and redirects.
    request: Row
    attempts: list[Row]
    # From the start request to this one. Each row also has the result of its page
    # and the "run" that it was found in.
    chain: list[Row]
    page: Row | None
    items: list[Row]
    errors: list[Row]
    notes: list[str] = field(default_factory=list)


def explain(
    recording: Recording,
    run: Run,
    request: Row,
    find_elsewhere: Callable[[str], Row | None] = lambda _: None,
) -> Explanation:
    """Explain a request. The answer is the first that fits.

    ``find_elsewhere`` looks for a parent in earlier runs, because a crawl that
    was resumed continues with the requests of the run before.
    """
    request = recording.last_attempt(request)
    page = recording.page(request)
    items = recording.items(request, page)
    errors = recording.errors(request)
    notes: list[str] = []
    if page is None:
        answer, summary = _explain_request(recording, run, request, notes)
    else:
        answer, summary = _explain_page(request, page, items, errors)
    chain = _chain(recording, run, request, find_elsewhere)
    if request["kind"] == Kind.INLINE and len(chain) > 1:
        notes.append(f"A callback awaited it, for {chain[-2]['url']}")
    if chain[0]["is_chain_cut"]:
        notes.append("The chain is longer. Its older part was not saved.")
    elif chain[0]["parent_id"] is not None:
        notes.append("The request before the first one is not in the recordings.")
    return Explanation(
        answer=answer,
        summary=summary,
        request=request,
        attempts=recording.attempts(request),
        chain=chain,
        page=page,
        items=items,
        errors=errors,
        notes=notes,
    )


def gaps(run: Run) -> list[str]:
    """Why a request can be missing in a recording, although it took place."""
    settings = json.loads(run.row["settings_json"] or "{}")
    stats = json.loads(run.row["stats_json"] or "{}")

    def count(name: str) -> int:
        return int(stats.get(f"blackbox/{name}", 0))

    found: list[str] = []
    if run.status is Status.RUNNING:
        found.append("The run is still going.")
    elif run.status is Status.CRASHED:
        found.append("The run crashed, so its last second is missing.")
    if settings.get("BLACKBOX_RECORD") == "failures" or count("requests_only_counted"):
        found.append(
            "This run saved failures and only some good pages. It counted "
            f"{count('requests_only_counted')} good requests without saving them, so "
            "a page that is missing here can have worked."
        )
    if count("requests_not_selected"):
        found.append(
            f"{count('requests_not_selected')} requests were not recorded, because "
            "the settings or the request asked for that."
        )
    if run.limit_step >= LimitStep.GOOD_REQUESTS:
        what = DESCRIPTIONS[run.limit_step]
        found.append(f"The recording became too large, so it stopped saving {what}.")
    lost = count("rows_lost") + count("internal_errors")
    if lost:
        found.append("The recorder had problems, so parts of the run are missing.")
    return found


def _explain_request(
    recording: Recording, run: Run, request: Row, notes: list[str]
) -> tuple[Answer, str]:
    """Explain a request without a page."""
    state = request["state"]
    if state == State.YIELDED:
        return (
            Answer.FILTERED,
            "yielded, but never scheduled. A spider middleware probably filtered it, "
            "such as the ones for depth and URL length",
        )
    if state == State.OFFSITE:
        host = urlsplit(request["url"]).hostname
        return Answer.OFFSITE, f'offsite, because "{host}" is not in allowed_domains'
    if state == State.DROPPED and request["error_type"]:
        return Answer.IGNORED, f"not downloaded: {request['error_text']}"
    if state == State.DROPPED:
        earlier = recording.earlier_with_same_fingerprint(request)
        if earlier is None:
            notes.append(
                "The first one is not in this run. With JOBDIR it can be in an "
                "earlier one."
            )
        else:
            notes.append(f"The first one: {earlier['url']} (request {earlier['id']})")
        return Answer.DUPLICATE, "dropped by the scheduler, usually as a duplicate"
    if state == State.FAILED:
        error = f"{request['error_type']}: {request['error_text']}"
        return Answer.DOWNLOAD_FAILED, f"the download failed. {error}"
    if state == State.DONE and request["record_level"] == "failures":
        notes.append("Only its basic data was saved, because a later request failed.")
        return Answer.WORKED, "counted as good"
    if state in (State.SCHEDULED, State.DOWNLOADING):
        return _explain_waiting(run, state)
    notes += gaps(run)
    return Answer.UNKNOWN, "the recording has no page for it"


def _explain_waiting(run: Run, state: str) -> tuple[Answer, str]:
    if run.limit_step is LimitStep.EVERYTHING:
        return (
            Answer.UNKNOWN,
            "scheduled. The recording was too large by then, so it does not say what "
            "happened next",
        )
    is_waiting = state == State.SCHEDULED
    what = "scheduled, but not downloaded" if is_waiting else "the download began, but"
    if run.status is Status.RUNNING:
        what = "still waiting" if is_waiting else "being downloaded"
        return Answer.NOT_DOWNLOADED, f"{what}. The run is still going"
    how = run.row["finish_reason"] or run.status
    verb = "before" if is_waiting else "did not finish before"
    return Answer.NOT_DOWNLOADED, f"{what} {verb} the run ended ({how})"


def _explain_page(
    request: Row, page: Row, items: list[Row], errors: list[Row]
) -> tuple[Answer, str]:
    reasons = json.loads(page["reasons_json"])
    callback = request["callback"]
    if Reason.HTTP_ERROR in reasons:
        status = page["status"]
        return (
            Answer.STATUS_REJECTED,
            f"the server answered {status}, and the spider does not accept that",
        )
    if Reason.CALLBACK_ERROR in reasons:
        who = callback
        if errors and errors[0]["stage"] == "errback":
            who = request["errback"]
        return Answer.CALLBACK_ERROR, f"{who} raised {_error_text(errors)}"
    if Reason.MIDDLEWARE_ERROR in reasons:
        return (
            Answer.MIDDLEWARE_ERROR,
            f"a spider middleware raised {_error_text(errors)}",
        )
    if not page["is_finished"]:
        return Answer.UNFINISHED, f"{callback} did not finish before the run ended"
    if Reason.EMPTY_OUTPUT in reasons:
        return Answer.NOTHING_YIELDED, f"{callback} yielded nothing"
    if lost := _lost_items(items):
        return Answer.ITEM_LOST, _describe_lost(lost, len(items))
    if Reason.MISSING_FIELD in reasons:
        return Answer.MISSING_FIELD, _describe_missing(items)
    if request["kind"] in (Kind.INLINE, Kind.OTHER):
        return Answer.WORKED, f"downloaded, with status {page['status']}"
    return Answer.WORKED, f"everything worked. {callback} yielded {output_text(page)}"


def _error_text(errors: list[Row]) -> str:
    if not errors:
        return "an error"
    return f"{errors[0]['type']}: {errors[0]['message']}"


def _lost_items(items: list[Row]) -> list[Row]:
    """Items that never came out of the pipelines."""
    outcomes = {ItemOutcome.DROPPED, ItemOutcome.ERROR}
    # If a middleware made other items, it replaced the ones that it removed.
    if all(row["position"] is not None for row in items):
        outcomes.add(ItemOutcome.FILTERED)
    return [row for row in items if row["outcome"] in outcomes]


def _describe_lost(lost: list[Row], total: int) -> str:
    first = lost[0]
    how = {
        ItemOutcome.DROPPED: "was dropped by a pipeline",
        ItemOutcome.ERROR: "failed in a pipeline",
        ItemOutcome.FILTERED: "was removed by a spider middleware",
    }[ItemOutcome(first["outcome"])]
    reason = f". {first['reason']}" if first["reason"] else ""
    if total == 1:
        return f"the item {how}{reason}"
    return f"{len(lost)} of {total} items were lost. The first {how}{reason}"


def _describe_missing(items: list[Row]) -> str:
    affected = [row for row in items if json.loads(row["missing_json"])]
    names = sorted({n for row in affected for n in json.loads(row["missing_json"])})
    fields = ", ".join(f'"{name}"' for name in names)
    verb = "is" if len(names) == 1 else "are"
    if len(items) == 1:
        return f"item yielded, but {fields} {verb} empty"
    return f"{fields} {verb} empty in {len(affected)} of {len(items)} items"


def output_text(row: Row) -> str:
    """Such as "1 item and 48 requests"."""
    parts = [
        f"{row[name]} {word if row[name] == 1 else word + 's'}"
        for name, word in (("n_items", "item"), ("n_requests", "request"))
        if row[name]
    ]
    return " and ".join(parts) or "nothing"


def _chain(
    recording: Recording,
    run: Run,
    request: Row,
    find_elsewhere: Callable[[str], Row | None],
) -> list[Row]:
    chain: list[Row] = []
    seen: set[str] = set()
    current: Row | None = request
    while current is not None and current["id"] not in seen:
        seen.add(current["id"])
        page = recording.page(current) or {}
        names = ("n_items", "n_requests", "reasons_json")
        result: Row = {name: page.get(name) for name in names}
        chain.insert(0, {"run": run.id} | result | current)
        parent_id = current["parent_id"]
        if parent_id is None:
            break
        current = recording.request(parent_id) or find_elsewhere(parent_id)
    return chain
