"""Turns finished records into rows, and counts what could not be saved."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from scrapy_blackbox.codec import Encoder, JsonObject
from scrapy_blackbox.inputs import CallbackInput
from scrapy_blackbox.options import RecordLevel
from scrapy_blackbox.outcomes import BodyState
from scrapy_blackbox.records import (
    ErrorText,
    ItemRecord,
    Page,
    RequestRecord,
)
from scrapy_blackbox.redact import Redactor
from scrapy_blackbox.store.writer import Row, RunWriter

Count = Callable[[str], None]


class Journal:
    """Saves records in a recording."""

    def __init__(self, writer: RunWriter, redactor: Redactor, count: Count) -> None:
        self._writer = writer
        self._redactor = redactor
        self._encoder = Encoder(redactor)
        self._count = count
        self._last_item_id = 0

    def save_run(self, run: dict[str, Any]) -> None:
        row = dict(run)
        for name in ("settings", "spider_args", "stats"):
            values = row.pop(name, None)
            if values is not None:
                row[f"{name}_json"] = json.dumps(self._encoder.fields(values).data)
        self._write("run", row, is_essential=True)

    def save_request(self, record: RequestRecord, inputs: Row | None = None) -> None:
        decision = record.decision
        record.is_saved = True
        self._write(
            "requests",
            {
                "id": record.row_id,
                "parent_id": record.parent_id,
                "root_id": record.root_id or record.row_id,
                "url": record.url,
                "key": decision.key and self._redactor.url(decision.key),
                "fingerprint": record.fingerprint,
                "method": record.method,
                "callback": record.callback,
                "errback": record.errback,
                "kind": record.kind,
                "attempt": record.attempt,
                "depth": record.depth,
                "priority": record.priority,
                "tags_json": json.dumps([*map(self._redactor.text, decision.tags)]),
                "note": decision.note and self._redactor.text(decision.note),
                "report": decision.report,
                "record_level": decision.record,
                "state": record.state,
                "http_status": record.http_status,
                "error_type": record.error_type,
                "error_text": record.error_text,
                "t_yielded": record.t_yielded,
                "t_scheduled": record.t_scheduled,
                "t_reached": record.t_reached,
                "t_started": _start_of_download(record),
                "t_left": record.t_left,
                "latency": record.latency,
                "is_chain_cut": record.is_chain_cut,
                **(inputs or {}),
            },
        )

    def save_parents(self, record: RequestRecord) -> None:
        """Save the chain above a request."""
        ancestor = record.parent
        while ancestor is not None:
            is_selected = ancestor.decision.record is not RecordLevel.NONE
            if is_selected and not ancestor.is_saved:
                self.save_request(ancestor)
            ancestor = ancestor.parent

    def save_page(self, page: Page, level: RecordLevel, settled_at: float) -> None:
        is_full = level is RecordLevel.FULL
        row = {
            "id": page.id,
            "request_id": page.request.row_id,
            "url": page.url,
            "status": page.status,
            "headers_json": json.dumps(self._redactor.headers(page.headers))
            if page.headers is not None and is_full
            else None,
            "encoding": page.encoding,
            "response_class": page.response_class,
            "body_size": page.body_size,
            "callback_ms": page.callback_seconds * 1000 if page.has_started else None,
            "n_items": page.n_items,
            "n_requests": page.n_requests,
            "reasons_json": json.dumps(sorted(page.reasons)),
            "is_finished": page.is_finished,
            "t_received": page.t_received,
            "t_settled": settled_at,
        }
        if page.input is not None and is_full:
            row |= {
                "input_callback": page.input.callback,
                "input_meta_json": json.dumps(page.input.meta),
                "input_kwargs_json": json.dumps(page.input.cb_kwargs),
                "replay_problem": page.input.replay_problem,
                "losses_json": json.dumps(_losses(page, page.input)),
            }
        self._write_page(page, row)
        for item in page.items:
            self.save_item(item, level)
        if page.error is not None:
            self.save_error(page.error, page.request, page)
        self._count("pages_saved")

    def save_item(self, item: ItemRecord, level: RecordLevel) -> None:
        self._last_item_id += 1
        is_full = level is RecordLevel.FULL
        request = item.page.request if item.page else item.request
        self._write(
            "items",
            {
                "id": self._last_item_id,
                "page_id": item.page and item.page.id,
                "request_id": request and request.row_id,
                "position": item.position,
                "item_class": item.item_class,
                "data_json": _json_or_none(item.data) if is_full else None,
                "final_json": _json_or_none(item.final) if is_full else None,
                "outcome": item.outcome,
                "reason": item.reason,
                "missing_json": json.dumps(sorted({*item.missing, *item.dropped})),
                "link": "page" if item.position is None else "item",
                "pipeline_ms": item.pipeline_ms,
            },
        )

    def save_error(
        self,
        error: ErrorText,
        request: RequestRecord | None,
        page: Page | None = None,
    ) -> None:
        self._write(
            "errors",
            {
                "request_id": request and request.row_id,
                "page_id": page and page.id,
                "stage": error.stage,
                "type": error.type,
                "message": error.message,
                "traceback": error.traceback,
                "t": error.t,
            },
        )

    def save_field_stats(self, row: Row) -> None:
        row = row | {"field": self._redactor.text(row["field"])}
        self._write("field_stats", row, is_essential=True)

    def _write_page(self, page: Page, row: Row) -> None:
        if page.body_state is BodyState.SAVED and page.body is not None:
            row["body_state"] = BodyState.SAVED
            if self._writer.write_body(row, page.body, has_failed=page.has_failed):
                self._count("bodies_saved")
                return
            page.body_state = BodyState.BUFFER_FULL
            self._count("bodies_lost_to_full_buffer")
        row["body_state"] = page.body_state
        self._write("pages", row)

    def _write(self, table: str, row: Row, *, is_essential: bool = False) -> None:
        if not self._writer.write(table, row, is_essential=is_essential):
            self._count("rows_lost")


def _losses(page: Page, callback_input: CallbackInput) -> list[str]:
    if page.is_complete:
        return callback_input.losses
    return [*callback_input.losses, "output: not read to the end"]


def _json_or_none(data: JsonObject | None) -> str | None:
    return None if data is None else json.dumps(data)


def _start_of_download(record: RequestRecord) -> float | None:
    """Scrapy measures the time from the start to the headers, but not the start."""
    if record.t_headers is None or record.latency is None:
        return None
    return max(record.t_headers - record.latency, record.t_reached or 0.0)
