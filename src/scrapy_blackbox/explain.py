"""Works out what happened to a request, from what a recording says."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlsplit

from scrapy_blackbox.inputs import callback_text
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
    # A retry or redirect took over.
    CONTINUED = "continued"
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
    """Explain a request, with the way that led to it.

    ``find_elsewhere`` looks for a parent in earlier runs, because a crawl that
    was resumed continues with the requests of the run before.
    """
    result = find_result(recording, run, request)
    chain = _chain(recording, run, request, find_elsewhere)
    notes = result.notes
    if result.is_awaited and len(chain) > len(result.attempts):
        waiting = chain[-len(result.attempts) - 1]
        notes = [f"A callback awaited it, for {waiting['url']}", *notes]
    if chain[0]["is_chain_cut"]:
        notes.append("The chain is longer. Its older part was not saved.")
    elif chain[0]["parent_id"] is not None:
        notes.append("The request before the first one is not in the recordings.")
    return Explanation(
        answer=result.answer,
        summary=result.summary,
        request=request,
        attempts=result.attempts,
        chain=chain,
        page=result.page,
        items=result.items,
        errors=result.errors,
        notes=notes,
    )


@dataclass(frozen=True, slots=True)
class Result:
    """How a request ended, without the way that led to it."""

    answer: Answer
    summary: str
    request: Row
    attempts: list[Row]
    page: Row | None
    items: list[Row]
    errors: list[Row]
    notes: list[str]

    @property
    def is_awaited(self) -> bool:
        return bool(self.attempts[0]["kind"] == Kind.INLINE)


def find_result(recording: Recording, run: Run, request: Row) -> Result:
    """Find out how a request ended. The answer is the first that fits."""
    page = recording.page(request)
    items = recording.items(request, page)
    errors = recording.errors(request)
    attempts = recording.attempts(request)
    notes: list[str] = []
    last = recording.last_attempt(request)
    if page is None and last["id"] != request["id"]:
        status = request["http_status"] or request["error_type"] or "nothing"
        answer = Answer.CONTINUED
        summary = f"the answer was {status}. Request {last['id']} continued it"
    elif page is None:
        answer, summary = _explain_request(recording, run, request, errors, notes)
    elif attempts[0]["kind"] == Kind.INLINE or _is_without_callback(attempts[0], page):
        answer = Answer.WORKED
        summary = f"downloaded, with status {page['status']}"
    else:
        answer, summary = _explain_page(request, page, items, errors)
    if answer is Answer.UNKNOWN:
        notes += gaps(run)
    return Result(answer, summary, request, attempts, page, items, errors, notes)


def _is_without_callback(first_attempt: Row, page: Row) -> bool:
    """Whether a component downloaded a page for itself, such as robots.txt."""
    is_other = first_attempt["kind"] == Kind.OTHER
    # A spider can also schedule such a request by itself, with a callback.
    return is_other and page["callback_ms"] is None and page["reasons_json"] == "[]"


def gaps(run: Run) -> list[str]:
    """Why a request can be missing in a recording, although it took place."""
    if _count(run, "exported_requests"):
        return ["This export only has some pages. See the complete recording."]
    settings = json.loads(run.row["settings_json"] or "{}")
    found: list[str] = []
    if run.status is Status.RUNNING:
        found.append("The run is still going, or it stopped in the last minutes.")
    elif run.status is Status.CRASHED:
        found.append("The run crashed, so the end of it is missing.")
    counted = _count(run, "requests_only_counted")
    if settings.get("BLACKBOX_RECORD") == "failures" or counted:
        found.append(
            f"This run saved failures and only some good pages. It counted {counted} "
            "good requests without saving them, so a page that is missing here can "
            "have worked."
        )
    if not_selected := _count(run, "requests_not_selected"):
        found.append(
            f"{not_selected} requests were not recorded, because the settings or the "
            "request asked for that."
        )
    if run.limit_step >= LimitStep.GOOD_REQUESTS:
        what = DESCRIPTIONS[run.limit_step]
        found.append(f"The recording became too large, so it stopped saving {what}.")
    if _count(run, "rows_lost") or _count(run, "internal_errors"):
        found.append("The recorder had problems, so parts of the run are missing.")
    return found


def misses_requests(run: Run) -> bool:
    """Whether requests took place that the recording knowingly does not have."""
    names = ("exported_requests", "requests_only_counted", "requests_not_selected")
    return run.limit_step >= LimitStep.GOOD_REQUESTS or any(
        _count(run, name) for name in (*names, "rows_lost")
    )


def _count(run: Run, name: str) -> int:
    stats = json.loads(run.row["stats_json"] or "{}")
    return int(stats.get(f"blackbox/{name}", 0))


def _is_complete(run: Run) -> bool:
    """Whether the state of a request in this run is surely its last one."""
    problems = ("rows_lost", "internal_errors", "requests_not_recorded")
    return run.status is Status.FINISHED and not any(_count(run, p) for p in problems)


def _explain_request(
    recording: Recording, run: Run, request: Row, errors: list[Row], notes: list[str]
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
        if earlier is None and _count(run, "exported_requests"):
            notes += gaps(run)
        elif earlier is None:
            notes.append(
                "The first one is not in this run. With JOBDIR it can be in an "
                "earlier one."
            )
        else:
            notes.append(f"The first one: {earlier['url']} (request {earlier['id']})")
        return Answer.DUPLICATE, "dropped by the scheduler, usually as a duplicate"
    if state == State.FAILED:
        return _explain_failure(request, errors)
    if state == State.DONE and request["record_level"] == "failures":
        notes.append("Only its basic data was saved, for the chain of a later request.")
        return Answer.WORKED, "counted as good"
    if state in (State.SCHEDULED, State.DOWNLOADING):
        return _explain_waiting(run, request)
    return Answer.UNKNOWN, "the recording has no page for it"


def _explain_failure(request: Row, errors: list[Row]) -> tuple[Answer, str]:
    error = f"{request['error_type']}: {request['error_text']}"
    if any(row["stage"] == "download" for row in errors):
        return Answer.DOWNLOAD_FAILED, f"the download failed. {error}"
    # Only the last attempt has a row in the errors. The next one is missing.
    return (
        Answer.UNKNOWN,
        f"one attempt failed. {error}. It was probably tried again, but the "
        "recording does not say how that ended",
    )


def _explain_waiting(run: Run, request: Row) -> tuple[Answer, str]:
    """Explain a request whose last known state is not an end."""
    if request["error_text"]:
        return Answer.UNKNOWN, f"scheduled. {request['error_text']}"
    if not _is_complete(run):
        # A request is saved when it is scheduled, and again when it is done.
        return (
            Answer.UNKNOWN,
            "scheduled. The recording does not say what happened next. It can have "
            "been waiting, or its download or callback was still running",
        )
    how = run.row["finish_reason"]
    if request["http_status"]:
        return (
            Answer.DOWNLOAD_FAILED,
            f"the server answered {request['http_status']}, but then a downloader "
            "middleware did not accept the response",
        )
    what = "scheduled, but not downloaded"
    if request["state"] == State.DOWNLOADING:
        what = "the download began, but did not finish"
    return Answer.NOT_DOWNLOADED, f"{what} before the run ended ({how})"


def _explain_page(
    request: Row, page: Row, items: list[Row], errors: list[Row]
) -> tuple[Answer, str]:
    reasons = json.loads(page["reasons_json"])
    callback = callback_text(request["callback"])
    if Reason.HTTP_ERROR in reasons:
        status = page["status"]
        return (
            Answer.STATUS_REJECTED,
            f"the server answered {status}, and the spider does not accept that",
        )
    if Reason.CALLBACK_ERROR in reasons:
        error = _first_error(errors, "callback", "errback")
        who = request["errback"] if error["stage"] == "errback" else callback
        return Answer.CALLBACK_ERROR, f"{who} raised {_error_text(error)}"
    if Reason.MIDDLEWARE_ERROR in reasons:
        error = _first_error(errors, "middleware")
        return Answer.MIDDLEWARE_ERROR, f"a middleware raised {_error_text(error)}"
    if not page["is_finished"]:
        return Answer.UNFINISHED, f"{callback} did not finish before the run ended"
    if Reason.EMPTY_OUTPUT in reasons:
        return Answer.NOTHING_YIELDED, f"{callback} yielded nothing"
    if lost := _describe_lost(items):
        return Answer.ITEM_LOST, lost
    if any(row["outcome"] == ItemOutcome.UNFINISHED for row in items):
        return Answer.UNFINISHED, "an item was still in the pipelines at the end"
    if Reason.MISSING_FIELD in reasons:
        return Answer.MISSING_FIELD, _describe_missing(items)
    if Reason.FIELD_DROP in reasons:
        text = _describe_missing(items)
        return (
            Answer.MISSING_FIELD,
            f"{text}, although earlier runs nearly always had it",
        )
    return Answer.WORKED, f"everything worked. {callback} yielded {output_text(page)}"


def _first_error(errors: list[Row], *stages: str) -> Row:
    """The error that ended a callback. A pipeline can have failed before."""
    unknown: Row = {"stage": stages[0], "type": "an error", "message": ""}
    return next((row for row in errors if row["stage"] in stages), unknown)


def _error_text(error: Row) -> str:
    return f"{error['type']}: {error['message']}" if error["message"] else error["type"]


def _describe_lost(items: list[Row]) -> str | None:
    """Items that never came out of the pipelines, or None if all did."""
    failed = {ItemOutcome.DROPPED, ItemOutcome.ERROR}
    lost = [row for row in items if row["outcome"] in failed]
    if lost:
        first = lost[0]
        is_dropped = first["outcome"] == ItemOutcome.DROPPED
        how = "was dropped by a pipeline" if is_dropped else "failed in a pipeline"
        how += f". {first['reason']}" if first["reason"] else ""
        if len(items) == 1:
            return f"the item {how}"
        return f"{len(lost)} of {len(items)} items were lost. The first {how}"
    removed = sum(row["outcome"] == ItemOutcome.FILTERED for row in items)
    # A middleware that yields new items probably replaced some that it removed.
    made = sum(row["position"] is None for row in items)
    if removed <= made:
        return None
    total = len(items) - made
    if total == 1:
        return "the item was removed by a spider middleware"
    replaced = f", and made {made} new" if made else ""
    return f"a spider middleware removed {removed} of {total} items{replaced}"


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
        names = ("n_items", "n_requests", "reasons_json", "callback_ms")
        result: Row = {name: page.get(name) for name in names}
        chain.insert(0, {"run": run.id} | result | current)
        parent_id = current["parent_id"]
        if parent_id is None:
            break
        current = recording.request(parent_id) or find_elsewhere(parent_id)
    return chain
