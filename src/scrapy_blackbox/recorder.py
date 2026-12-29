"""Follows every request, page and item of a crawl, and saves what matters."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial, wraps
from inspect import signature
from pathlib import Path
from threading import Thread
from time import monotonic
from typing import Any, ParamSpec, Self, TypeVar
from uuid import uuid4
from weakref import WeakKeyDictionary

from itemadapter import ItemAdapter
from scrapy import Request, Spider, signals
from scrapy.crawler import Crawler
from scrapy.downloadermiddlewares.offsite import OffsiteMiddleware
from scrapy.exceptions import CloseSpider, IgnoreRequest, NotConfigured
from scrapy.http import BodyFileResponse, Response, TextResponse
from scrapy.http.request import NO_CALLBACK
from scrapy.spidermiddlewares.httperror import HttpError
from scrapy.utils.asyncio import is_asyncio_available
from twisted.internet.defer import Deferred
from twisted.python.failure import Failure

from scrapy_blackbox.buffer import BodyBuffer
from scrapy_blackbox.codec import Encoder
from scrapy_blackbox.config import (
    Config,
    is_enabled,
    recordings_folder,
)
from scrapy_blackbox.error_text import MAX_ERROR_LENGTH, error_message, last_words
from scrapy_blackbox.fields import FieldStats, FieldWatcher, is_empty_value
from scrapy_blackbox.inputs import (
    InputReader,
    callback_name,
    callback_text,
    name_of_callback,
)
from scrapy_blackbox.journal import Journal
from scrapy_blackbox.limits import DESCRIPTIONS, LimitStep, limit_step
from scrapy_blackbox.options import RecordLevel, ReportMode
from scrapy_blackbox.outcomes import BodyState, ItemOutcome, Kind, Reason, State
from scrapy_blackbox.policy import META_KEY, Decision, Policy, with_inherited
from scrapy_blackbox.records import (
    MIDDLEWARE_STAGE,
    ErrorText,
    ItemRecord,
    ItemsInTransit,
    Page,
    RequestRecord,
    current_item,
    current_request,
)
from scrapy_blackbox.report import ReportOptions, write_report
from scrapy_blackbox.responses import (
    content_type,
    encoding,
    headers_to_text,
    response_class_name,
)
from scrapy_blackbox.run_info import describe_run
from scrapy_blackbox.selection import Selector, failure_reasons, initial_body_state
from scrapy_blackbox.store.baseline import drop_name
from scrapy_blackbox.store.item_counts import (
    ItemHistory,
    are_all_counted,
    count_items,
    kind_of_crawl,
)
from scrapy_blackbox.store.runs import (
    DROPPED_FIELD,
    FEW_ITEMS,
    clean_folder,
    find_baseline,
    find_item_history,
    folder_name,
    has_failures,
    list_finished_runs,
    read_run,
)
from scrapy_blackbox.store.writer import RunWriter
from scrapy_blackbox.text import one_line
from scrapy_blackbox.upload import Uploader

logger = logging.getLogger(__name__)

P = ParamSpec("P")
T = TypeVar("T")

# After this many errors of its own, the recorder turns itself off.
MAX_INTERNAL_ERRORS = 10


SECONDS_BETWEEN_FIELD_STATS = 30

# How long the end of a run waits until old runs are deleted.
SECONDS_FOR_CLEANING = 5


LEVELS_WITH_DATA = (RecordLevel.FAILURES, RecordLevel.FULL)


def guarded(hook: Callable[P, T]) -> Callable[P, T | None]:
    """Keep every error of a hook away from the crawl, and count it.

    Signals offer more arguments than a hook needs, so the others are dropped.
    """
    accepted = signature(hook).parameters.keys()

    @wraps(hook)
    def run(*args: P.args, **kwargs: P.kwargs) -> T | None:
        recorder: Any = args[0]
        if not recorder.is_on:
            return None
        wanted: Any = {name: kwargs[name] for name in accepted & kwargs.keys()}
        try:
            return hook(*args, **wanted)
        except Exception:
            recorder.note_internal_error()
            return None

    return run


class Recorder:
    """The Scrapy extension that owns the recording of one run.

    Its hooks are called by signals and by the small components in
    ``middlewares``.
    """

    def __init__(self, crawler: Crawler) -> None:
        self._crawler = crawler
        self._config = Config.from_settings(crawler.settings)
        self._policy = Policy(self._config)
        self._redactor = self._config.redactor()
        self._encoder = Encoder(self._redactor)
        self._input_reader = InputReader(self._redactor)
        self._selector = Selector(self._config.first_n)
        self._field_stats = FieldStats()
        self._watcher = FieldWatcher()
        self._item_history = ItemHistory()
        self._save_field_stats_at = monotonic() + 1

        self.is_on = False
        self._internal_errors = 0
        self._writer: RunWriter | None = None
        self._journal: Journal
        self._cleaner: Thread | None = None
        self._uploader: Uploader | None = None
        self._run: dict[str, Any] = {}
        self._limit_step = LimitStep.NOTHING
        self._good_callbacks: set[str] = set()
        self._started_at = monotonic()
        self._offsite: OffsiteMiddleware | None = None
        self._sees_failures = False
        # The item observer is always there.
        pipelines = crawler.settings.get_component_priority_dict_with_base(
            "ITEM_PIPELINES"
        )
        self._has_pipelines = len(pipelines) > 1

        self._open: dict[int, RequestRecord] = {}
        self._pages: WeakKeyDictionary[Response, Page] = WeakKeyDictionary()
        self._last_page_id = 0
        self._bodies = BodyBuffer(self._buffer_size)
        self._items_to_engine = ItemsInTransit()
        self._items_to_pipelines = ItemsInTransit()

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        if not is_enabled(crawler.settings):
            raise NotConfigured
        recorder = cls(crawler)
        for signal, hook in (
            (signals.spider_opened, recorder.spider_opened),
            (signals.spider_closed, recorder.spider_closed),
            (signals.request_scheduled, recorder.request_scheduled),
            (signals.request_dropped, recorder.request_dropped),
            (signals.request_reached_downloader, recorder.request_reached_downloader),
            (signals.headers_received, recorder.headers_received),
            (signals.request_left_downloader, recorder.request_left_downloader),
            (signals.response_downloaded, recorder.response_downloaded),
            (signals.response_received, recorder.response_received),
            (signals.spider_error, recorder.spider_error),
            (signals.item_scraped, recorder.item_scraped),
            (signals.item_dropped, recorder.item_dropped),
            (signals.item_error, recorder.item_error),
        ):
            crawler.signals.connect(hook, signal=signal)
        return recorder

    # The run

    def spider_opened(self, spider: Spider) -> None:
        self._started_at = monotonic()
        now = datetime.now(UTC)
        run_id = f"{now:%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"
        try:
            folder = recordings_folder(self._config) / folder_name(spider.name)
            self._run = {"run_id": run_id, "started_at": now.isoformat()}
            self._run |= describe_run(self._crawler, spider, self._redactor)
            self._learn_from_earlier_runs(folder)
            path = folder / f"{run_id}.db"
            self._writer = RunWriter(path, self._buffer_size)
            self._journal = Journal(self._writer, self._redactor, self._count)
            self._journal.save_run(self._run)
        except Exception:
            self._count("internal_errors")
            logger.exception("Cannot start a recording. This run is not recorded.")
            return
        self.is_on = True
        self._prepare_upload(spider, path)
        self._connect_to_engine()
        # In a thread, because this can read and delete large files.
        self._cleaner = Thread(
            target=clean_folder, args=(folder, self._config.keep_runs), daemon=True
        )
        self._cleaner.start()

    async def spider_closed(self, spider: Spider, reason: str) -> None:
        if self._writer is None:
            return
        for record in list(self._open.values()):
            self._finish_record(record)
        self._save_end_of_run(reason)
        self.is_on = False
        # In a thread, because other spiders can run in the same event loop.
        if is_asyncio_available():
            is_complete = await asyncio.to_thread(self._close_files, self._writer)
        else:
            is_complete = self._close_files(self._writer)
        if self._writer.lost_rows:
            self._count("rows_lost", self._writer.lost_rows)
        if is_complete:
            logger.info("Saved the recording %s", self._writer.path)
        if self._uploader is not None:
            await self._upload(self._uploader, spider)
        if self._config.report is not ReportMode.OFF:
            if is_asyncio_available():
                await asyncio.to_thread(self._write_report, self._writer.path)
            else:
                self._write_report(self._writer.path)

    def _write_report(self, path: Path) -> None:
        """Write the HTML report next to the recording. Never raises an error."""
        try:
            run = read_run(path)
            if self._config.report is ReportMode.FAILURES and not has_failures(run):
                return
            target = path.with_suffix(".html")
            max_bytes = self._config.report_max_mb * 1024 * 1024
            options = ReportOptions(
                has_bodies=self._config.report_bodies, max_bytes=max_bytes
            )
            write_report(run, target, options)
        except Exception:
            self._count("reports_failed")
            logger.exception("Cannot write the report. The recording is not affected.")
        else:
            self._count("reports")
            logger.info("Wrote the report %s", target)

    def _prepare_upload(self, spider: Spider, path: Path) -> None:
        """Find mistakes now, and not after hours of crawling."""
        if self._config.export_uri is None:
            return
        uploader = Uploader(path, self._config.export_uri, spider.name, self._redactor)
        try:
            uploader.prepare(self._crawler)
        except Exception as error:
            self._count("uploads_failed")
            logger.error(
                "The recording of this run will not be uploaded. "
                "BLACKBOX_EXPORT_URI does not work: %s",
                uploader.describe(error),
            )
        else:
            self._uploader = uploader

    async def _upload(self, uploader: Uploader, spider: Spider) -> None:
        """Send the recording away. The local file stays, whatever happens."""
        try:
            await uploader.upload(spider)
        except (Exception, asyncio.CancelledError) as error:
            self._count("uploads_failed")
            logger.error(
                "Cannot upload the recording to %s. The local file stays. %s",
                uploader.target,
                uploader.describe(error),
            )
            if isinstance(error, asyncio.CancelledError):
                raise
        else:
            self._count("uploads")
            logger.info("Uploaded the recording to %s", uploader.target)

    @guarded
    def _finish_record(self, record: RequestRecord) -> None:
        """Save a request that was still in progress when the run ended."""
        if record.is_saved and not record.has_started:
            # It still waits in the queue, as its row says already.
            self._forget(record)
        elif record.page is not None:
            for item in record.page.items:
                item.outcome = item.outcome or ItemOutcome.UNFINISHED
            self._settle(record.page)
        elif record.has_started and record.t_reached is None:
            # Such as a middleware that returned a new request without a parent.
            record.error_text = (
                "A downloader middleware probably used something else in its place"
            )
            self._close(record, record.state)
        elif record.t_left is not None and not self._sees_failures:
            # It failed, or the end of the run cancelled it.
            record.error_type = record.error_type or "NoResponse"
            self._close(record, State.FAILED)
        else:
            self._close(record, record.state)

    def _close_files(self, writer: RunWriter) -> bool:
        if self._cleaner is not None:
            self._cleaner.join(SECONDS_FOR_CLEANING)
        return writer.close()

    def _save_field_stats(self) -> None:
        for row in self._field_stats.rows():
            self._journal.save_field_stats(row)

    def _save_end_of_run(self, reason: str) -> None:
        try:
            self._save_field_stats()
            try:
                self._report_losses(reason)
            except Exception:
                # The recording of this run must still be complete.
                self.note_internal_error()
            self._run |= {
                "finished_at": datetime.now(UTC).isoformat(),
                "finish_reason": reason,
                "stats": self._crawler.stats.get_stats(),
                "good_callbacks_json": json.dumps(sorted(self._good_callbacks)),
                "limit_step": self._limit_step,
            }
            self._journal.save_run(self._run)
        except Exception:
            self.note_internal_error()

    def _learn_from_earlier_runs(self, folder: Path) -> None:
        """Find out what is normal. An error must not keep this run from being saved."""
        config = self._config
        if not (config.watch_fields or config.watch_items):
            return
        try:
            runs = list_finished_runs(folder)
            if config.watch_fields:
                self._watcher = FieldWatcher(find_baseline(runs))
            if config.watch_items:
                kind = self._kind_of_crawl()
                # A damaged file of accept is only reported once.
                warns = not config.watch_fields
                self._item_history = find_item_history(runs, kind, warns=warns)
                if runs and all(run.kind != kind for run in runs):
                    logger.info(
                        "No earlier run had the same arguments, so nobody knows how "
                        "many items are normal."
                    )
        except Exception:
            self.note_internal_error()

    def _kind_of_crawl(self) -> str:
        spider_args = self._run["spider_args"]
        if spider_args is None:
            return kind_of_crawl(None)
        # As they are saved, with all secrets hidden.
        return kind_of_crawl(self._encoder.fields(spider_args).data)

    def _report_losses(self, reason: str) -> None:
        """Warn about what earlier runs had, and this one has not."""
        n_fields = self._report_dropped_fields() if self._config.watch_fields else 0
        is_checked = self._config.watch_items and self._has_all_items(reason)
        n_classes = self._report_few_items() if is_checked else 0
        if n_fields or n_classes:
            # With the run, since a newer one can be a crawl with other arguments.
            logger.warning(
                "If this is right, tell the recorder: "
                "scrapy blackbox accept %s --run %s",
                self._run["spider"],
                self._run["run_id"],
            )
        if n_classes:
            logger.warning(
                "If the spider only yields new items, a small number is normal. Then "
                "set BLACKBOX_WATCH_ITEMS to False."
            )

    def _has_all_items(self, reason: str) -> bool:
        """Whether the number of items says something about the site."""
        if reason != "finished" or self._crawler.settings.get("JOBDIR"):
            return False
        stats, counts = self._crawler.stats.get_stats(), self._field_stats.counts()
        if self.is_on and are_all_counted(stats, counts):
            return True
        logger.info("Not all items were counted, so their number is not checked.")
        return False

    def _report_few_items(self) -> int:
        """Warn about classes of items that are much rarer than normally."""
        drops = self._item_history.find_drops(count_items(self._field_stats.counts()))
        for drop in drops:
            self._crawler.stats.set_value(f"{FEW_ITEMS}{drop.item_class}", drop.items)
            logger.warning("%s.", one_line(str(drop)))
        if drops:
            self._count("item_warnings", len(drops))
        return len(drops)

    def _report_dropped_fields(self) -> int:
        """Warn about fields that are empty much more often than normally."""
        drops = self._watcher.find_drops(self._field_stats)
        for drop in drops:
            name = drop_name(drop.callback, drop.item_class, drop.name)
            self._crawler.stats.set_value(
                f"{DROPPED_FIELD}{name}", round(drop.rate * 100)
            )
            logger.warning("%s.", drop)
        if drops:
            self._count("field_warnings", len(drops))
        if self._watcher.is_learning(self._field_stats):
            logger.info(
                "Learning which fields are normally filled, because no earlier run "
                "has enough items to compare with."
            )
        return len(drops)

    # The size limit

    def _check_limit(self) -> None:
        """Save less from now on if the file has become too large."""
        if self._writer is None:
            return
        max_size = self._config.max_run_mb * 1024 * 1024
        step = limit_step(self._writer.expected_file_size, max_size)
        if step <= self._limit_step:
            return
        self._limit_step = step
        logger.warning(
            "The recording has %.1f MB. BLACKBOX_MAX_RUN_MB is %d, so it no longer "
            "saves %s.",
            self._writer.expected_file_size / 1024**2,
            self._config.max_run_mb,
            DESCRIPTIONS[step],
        )
        if step is LimitStep.EVERYTHING:
            self._turn_off()

    def _level(self, decision: Decision) -> RecordLevel:
        """The level of a request, which the size limit can lower."""
        if decision.record is RecordLevel.NONE:
            return RecordLevel.NONE
        if self._limit_step >= LimitStep.GOOD_REQUESTS:
            return RecordLevel.FAILURES
        return decision.record

    def _limit_drops_body(self, page: Page) -> bool:
        is_good = not page.reasons
        last_step = LimitStep.GOOD_BODIES if is_good else LimitStep.ALL_BODIES
        return self._limit_step >= last_step

    def _drop_body(self, page: Page) -> None:
        self._bodies.release(page)
        if page.body_state is BodyState.SAVED:
            page.body = None
            page.body_state = BodyState.CAP_REACHED

    def _turn_off(self) -> None:
        self.is_on = False
        self._crawler.signals.connect(
            self._count_unrecorded_request, signal=signals.request_scheduled
        )
        self._count("requests_abandoned", len(self._open))
        self._open.clear()
        self._bodies.clear()

    def _count_unrecorded_request(self) -> None:
        self._count("requests_not_recorded")

    def note_internal_error(self) -> None:
        """Log an error of the recorder. Call this from an except block."""
        self._count("internal_errors")
        self._internal_errors += 1
        logger.exception("The recorder failed. The crawl is not affected.")
        if self._internal_errors < MAX_INTERNAL_ERRORS:
            return
        self._turn_off()
        logger.error(
            "The recorder failed %d times and is now off for the rest of the run.",
            self._internal_errors,
        )

    # Requests

    @guarded
    def request_yielded(self, record: RequestRecord | None, request: Request) -> None:
        """A callback or errback yielded a request."""
        self._pass_on_options(record, request)
        child = self._register(request, self._parent_of(request, record), Kind.CALLBACK)
        child.t_yielded = self._now()
        if record is not None and record.page is not None:
            record.page.n_requests += 1
            record.page.yielded[request.id] = child

    def _pass_on_options(self, parent: RequestRecord | None, request: Request) -> None:
        """Give a request the options of its parent that has ``inherit``."""
        if parent is None or parent.decision.passed_on is None:
            return
        options = with_inherited(parent.decision.passed_on, request.meta.get(META_KEY))
        if options is not None:
            # A new dict, because the spider can use its own for other requests.
            request.meta[META_KEY] = options

    @guarded
    def request_passed(self, record: RequestRecord | None, request: Request) -> None:
        """A yielded request got through the spider middlewares."""
        if request.id not in self._open:
            # Another middleware made it, or replaced the one it was given.
            self._register(request, self._parent_of(request, record), Kind.CALLBACK)
        if record is not None and record.page is not None:
            record.page.yielded.pop(request.id, None)

    @guarded
    def request_scheduled(self, request: Request) -> None:
        record = self._open.get(request.id)
        if record is None:
            parent = self._parent_of(request, None)
            kind = Kind.START if request.parent_id is None else Kind.OTHER
            record = self._register(request, parent, kind)
            self._supersede(parent)
        elif record.has_started:
            # A downloader middleware returned the same object to try it again.
            earlier = record
            record = self._register(request, earlier, Kind.RETRY)
            record.kind, record.attempt = Kind.RETRY, earlier.attempt + 1
            self._supersede(earlier)
        elif record.state is not State.YIELDED:
            # The spider yielded the same object twice.
            record = self._register(request, record.parent, record.kind)
        else:
            # Spider middlewares change these after the callback yields.
            record.depth = _depth_of(request)
            record.priority = request.priority
            record.decision = self._decide(request)
        record.t_scheduled = self._now()
        if self._is_offsite(request):
            self._close(record, State.OFFSITE)
            return
        record.state = State.SCHEDULED
        self._check_limit()
        if self._level(record.decision) in (RecordLevel.EVENTS, RecordLevel.FULL):
            # Saved now as well, in case the process is killed.
            record.fingerprint = self._fingerprint(request)
            self._journal.save_request(record)
            # Not kept, because many requests can wait in the queue.
            record.fingerprint = None

    @guarded
    def request_dropped(self, request: Request) -> None:
        if record := self._open.get(request.id):
            record.fingerprint = self._fingerprint(request)
            self._close(record, State.DROPPED)

    @guarded
    def request_starts(self, request: Request) -> None:
        """The first downloader middleware received a request."""
        record = self._open.get(request.id)
        is_awaited_again = (
            # A callback awaits the request of its own response.
            record is not None and record is self._waiting_callback()
        )
        if (record is None or is_awaited_again) and self._is_unscheduled(request):
            record = self._register_unscheduled(request)
        elif record is None:
            # The scheduler loaded it from an earlier run, or got it from another
            # process.
            kind = Kind.START if request.parent_id is None else Kind.CALLBACK
            record = self._register(request, None, kind)
        record.has_started = True
        record.own_kwargs = frozenset(request.cb_kwargs)
        is_recorded = record.decision.record is not RecordLevel.NONE
        if is_recorded and record.is_scheduled:
            record.fingerprint = self._fingerprint(request)
        elif is_recorded and record.awaited_by is not None:
            # Helps a replay to find the answer.
            record.fingerprint = self._fingerprint(request)
        # A request that another component makes now belongs to nobody.
        current_request.set(None)

    @guarded
    def request_reached_downloader(self, request: Request) -> None:
        if record := self._open.get(request.id):
            record.state = State.DOWNLOADING
            record.t_reached = self._now()

    @guarded
    def headers_received(self, request: Request) -> None:
        if record := self._open.get(request.id):
            record.t_headers = self._now()

    @guarded
    def request_left_downloader(self, request: Request) -> None:
        if record := self._open.get(request.id):
            record.t_left = self._now()

    @guarded
    def response_downloaded(self, response: Response, request: Request) -> None:
        if record := self._open.get(request.id):
            record.http_status = response.status
            record.latency = request.meta.get("download_latency")

    @guarded
    def attempt_failed(self, request: Request, exception: Exception) -> None:
        """A download failed. Another middleware can still retry it."""
        if record := self._open.get(request.id):
            self._note_error(record, exception)

    @guarded
    def request_failed(self, request: Request, exception: Exception) -> None:
        """No middleware could recover from an error of the download.

        This does not see every error of a scheduled request. See
        ``_connect_to_engine``.
        """
        record = self._open.get(request.id)
        if record is not None and not (record.is_scheduled and self._sees_failures):
            self._fail(record, request, exception)

    @guarded
    def _download_failed(self, request: Request, failure: Failure) -> None:
        """The engine passes a failure to the spider. The errback runs next."""
        record = self._open.get(request.id)
        current_request.set(record)
        if record is None or failure.value is None:
            return
        record.is_active = request.errback is not None
        self._fail(record, request, failure.value)

    def _connect_to_engine(self) -> None:
        """Use two parts of Scrapy that are not public.

        The recording is less exact without them, but it still works.
        """
        try:
            self._offsite = self._crawler.get_downloader_middleware(OffsiteMiddleware)
        except Exception:
            logger.warning("Offsite requests will not be marked in the recording.")
        try:
            self._watch_failures()
        except Exception:
            logger.warning("Some failed downloads will have no cause in the recording.")

    def _watch_failures(self) -> None:
        """Learn about every failed download when the engine does.

        No signal and no middleware is told if a downloader middleware raises an
        error for a response, and none knows when an errback starts.
        """
        scraper = self._crawler.engine.scraper
        original = scraper.enqueue_scrape

        def enqueue_scrape(result: Response | Failure, request: Request) -> Any:
            if not isinstance(result, Failure):
                return original(result, request)
            self._download_failed(request, result)
            record = current_request.get()
            finished = original(result, request)
            if record is not None and isinstance(finished, Deferred):
                finished.addBoth(partial(_deactivate, record))
            return finished

        scraper.enqueue_scrape = enqueue_scrape  # type: ignore[method-assign]
        self._sees_failures = True

    def _fail(
        self, record: RequestRecord, request: Request, exception: BaseException
    ) -> None:
        self._note_error(record, exception)
        # Such as robots.txt. After a response it is a failure, because the spider
        # expected a page, for example at the end of a redirect loop.
        is_ignored = isinstance(exception, IgnoreRequest) and not record.http_status
        if is_ignored or isinstance(exception, CloseSpider):
            self._close(record, State.DROPPED)
            return
        self._close(record, State.FAILED, self._describe_request(request, record))
        if record.is_saved:
            error = self._describe_error("download", exception)
            self._journal.save_error(error, record)

    def _note_error(self, record: RequestRecord, exception: BaseException) -> None:
        record.error_type = type(exception).__name__
        record.error_text = self._message_of(exception)

    def _register(
        self,
        request: Request,
        parent: RequestRecord | None,
        kind: Kind,
    ) -> RequestRecord:
        retry_times = _count_in_meta(request, "retry_times")
        redirect_times = _count_in_meta(request, "redirect_times")
        attempt = 1
        if parent is not None and retry_times > parent.retry_times:
            kind, attempt = Kind.RETRY, parent.attempt + 1
        elif parent is not None and redirect_times > parent.redirect_times:
            kind = Kind.REDIRECT
        # A spider can yield the same object again. Each time is a new request.
        same = parent if parent is not None and parent.id == request.id else None
        same = self._open.get(request.id, same)
        repeat = 0 if same is None else same.repeat + 1
        if parent is not None:
            parent_id: str | None = parent.id_for_children()
            root_id = parent.root_id or parent_id
        else:
            parent_id = None if request.parent_id is None else str(request.parent_id)
            root_id = None
        # A retry or redirect keeps the rule of the first attempt.
        attempt_of = parent if kind in (Kind.RETRY, Kind.REDIRECT) else None
        errback = request.errback
        record = RequestRecord(
            id=request.id,
            parent_id=parent_id,
            root_id=root_id,
            parent=parent,
            decision=self._decide(request, attempt_of),
            url=self._redactor.url(request.url),
            method=request.method,
            callback=self._name_of_callback(request),
            errback=None if errback is None else callback_name(errback),
            kind=kind,
            attempt=attempt,
            depth=_depth_of(request),
            priority=request.priority,
            state=State.YIELDED,
            retry_times=retry_times,
            redirect_times=redirect_times,
            repeat=repeat,
            earlier=self._open.get(request.id),
        )
        self._open[request.id] = record
        return record

    def _register_unscheduled(self, request: Request) -> RequestRecord:
        """Register a request that a callback awaits, or a component needs."""
        previous = self._parent_of(request, None)
        waiting = self._waiting_callback()
        if previous is not None and _is_next_attempt(request, previous):
            record = self._register(request, previous, Kind.OTHER)
            record.awaited_by = previous.awaited_by
            self._supersede(previous)
        elif waiting is not None:
            self._pass_on_options(waiting, request)
            record = self._register(request, waiting, Kind.INLINE)
            record.awaited_by = waiting
            if waiting.page is not None:
                waiting.page.has_inline_requests = True
            # Together they show in which order the callback made them.
            record.t_yielded = self._now()
        else:
            record = self._register(request, None, Kind.OTHER)
        record.is_scheduled = False
        return record

    def _waiting_callback(self) -> RequestRecord | None:
        """The request whose callback awaits something at this moment."""
        waiting = current_request.get()
        item = current_item.get()
        is_in_pipeline = item is not None and item.outcome is None
        if waiting is None or not waiting.is_active or is_in_pipeline:
            return None
        return waiting

    def _is_unscheduled(self, request: Request) -> bool:
        """Whether a component downloads this request without the scheduler."""
        middlewares = getattr(self._crawler.engine.downloader, "middleware", None)
        # Private in Scrapy, so it can disappear.
        requests = getattr(middlewares, "_unscheduled_requests", None)
        if requests is None:
            return request.callback is NO_CALLBACK
        return request in requests

    def _decide(
        self, request: Request, attempt_of: RequestRecord | None = None
    ) -> Decision:
        return self._policy.decide(
            request.meta.get(META_KEY),
            url=request.url,
            callback=callback_text(self._name_of_callback(request)),
            earlier=None if attempt_of is None else attempt_of.decision,
        )

    def _name_of_callback(self, request: Request) -> str:
        spider = self._crawler.spider
        if spider is None:
            return callback_name(request.callback)
        return name_of_callback(request, spider)

    def _parent_of(
        self, request: Request, candidate: RequestRecord | None
    ) -> RequestRecord | None:
        # If a spider yields the request of its response again, it is its own
        # parent for Scrapy.
        if candidate is not None and candidate.id in (request.parent_id, request.id):
            return candidate
        if request.parent_id in (None, request.id):
            return None
        return self._open.get(request.parent_id)

    def _supersede(self, record: RequestRecord | None) -> None:
        """Finish an attempt that a retry or redirect has taken over from."""
        if record is not None and record.page is None and record.id in self._open:
            has_failed = record.error_type is not None
            state = State.FAILED if has_failed else State.DONE
            self._close(record, state, is_final=False)

    def _close(
        self,
        record: RequestRecord,
        state: State,
        inputs: dict[str, Any] | None = None,
        *,
        is_final: bool = True,
    ) -> None:
        """Save a request that will not change any more, if its level says so.

        An attempt that is not final does not count as a failure.
        """
        self._forget(record)
        record.state = state
        level = self._level(record.decision)
        is_failure = is_final and state is State.FAILED
        if level is RecordLevel.NONE:
            self._count("requests_not_selected")
        elif level is not RecordLevel.FAILURES or is_failure or record.is_saved:
            self._journal.save_request(record, inputs)
            if is_failure:
                self._journal.save_parents(record)
        elif record.awaited_by is not None and record.awaited_by.page is not None:
            # A replay needs it if the page of the callback is saved.
            record.awaited_by.page.dropped_requests.append(record)
        else:
            self._count("requests_only_counted")

    def _forget(self, record: RequestRecord) -> None:
        record.is_closed = True
        if self._open.get(record.id) is not record:
            return
        earlier = record.earlier
        while earlier is not None and earlier.is_closed:
            earlier = earlier.earlier
        record.earlier = None
        if earlier is None:
            del self._open[record.id]
        else:
            self._open[record.id] = earlier

    def _describe_request(
        self, request: Request, record: RequestRecord
    ) -> dict[str, Any]:
        """The input of a request that never got a response."""
        if record.decision.record not in LEVELS_WITH_DATA:
            return {}
        return self._input_reader.describe(request, record.decision.redact)

    def _is_offsite(self, request: Request) -> bool:
        """Ask Scrapy's own middleware, which tells nobody what it filters."""
        if self._offsite is None or self._crawler.spider is None:
            return False
        if request.dont_filter or request.meta.get("allow_offsite"):
            return False
        return not self._offsite.should_follow(request, self._crawler.spider)

    def _fingerprint(self, request: Request) -> str | None:
        """The fingerprint, if the project can make one for this request."""
        # Scrapy remembers the fingerprint of a request object. If its duplicate
        # filter does not need it now, a middleware can still change the request, so
        # it must not be remembered yet.
        is_early = request.dont_filter or self._is_unscheduled(request)
        with suppress(Exception):
            subject = request.copy() if is_early else request
            return self._crawler.request_fingerprinter.fingerprint(subject).hex()
        return None

    # Pages

    @guarded
    def response_received(self, response: Response, request: Request) -> None:
        record = self._open.get(request.id)
        if record is None:
            return
        self._last_page_id += 1
        page = self._create_page(self._last_page_id, response, record)
        record.page = page
        record.http_status = response.status
        dropped = self._bodies.add(page, self._bytes_in_queue())
        if dropped:
            self._count("bodies_lost_to_full_buffer", dropped)
        if page.is_for_callback:
            self._pages[response] = page
            return
        page.is_finished = True
        waiting = record.awaited_by.page if record.awaited_by else None
        if waiting is not None:
            # Decided together, because a replay needs both or none.
            waiting.inline_pages.append(page)
        else:
            self._settle(page)

    @guarded
    def response_enters(self, response: Response) -> None:
        """The spider middleware nearest to the engine received a response."""
        page = self._pages.get(response)
        if page is not None:
            page.request.is_active = True
        current_request.set(None if page is None else page.request)

    @guarded
    def callback_starts(self, response: Response) -> None:
        page = self._pages.get(response)
        if page is None or self._crawler.spider is None:
            return
        page.has_started = True
        if response.request is not None:
            # Scrapy only sets it later, and then a missing depth becomes 0.
            page.request.depth = _depth_of(response.request) or 0
        decision = page.request.decision
        if decision.record in LEVELS_WITH_DATA:
            page.input = self._input_reader.read(
                response,
                self._crawler.spider,
                page.request.own_kwargs,
                decision.redact,
            )

    @guarded
    def record_for(self, response: Response | None) -> RequestRecord | None:
        """The request whose callback or errback made an output."""
        page = None if response is None else self._pages.get(response)
        if page is not None:
            return page.request
        # The errback of a failed download has no response. A request in another
        # state was only left behind by unrelated work.
        record = current_request.get()
        has_failed = record and record.state in (State.FAILED, State.DROPPED)
        return record if has_failed else None

    @guarded
    def callback_ran(self, record: RequestRecord | None, seconds: float) -> None:
        if record is not None and record.page is not None:
            record.page.callback_seconds += seconds

    @guarded
    def callback_failed(
        self, response: Response | None, exception: BaseException
    ) -> None:
        """A callback or errback raised an error, or never started."""
        page = None if response is None else self._pages.get(response)
        if page is None:
            return
        page.is_complete = page.has_started
        if page.has_started:
            self._note_page_error(page, "callback", exception)
        else:
            stage = MIDDLEWARE_STAGE if page.request.errback is None else "errback"
            self._note_page_error(page, stage, exception)

    @guarded
    def middleware_failed(
        self, response: Response | None, exception: BaseException
    ) -> None:
        """A spider middleware raised an error, or none recovered from one."""
        page = None if response is None else self._pages.get(response)
        if page is not None:
            self._note_page_error(page, MIDDLEWARE_STAGE, exception)

    @guarded
    def callback_completed(self, record: RequestRecord | None) -> None:
        if record is not None and record.page is not None:
            record.page.is_complete = True

    def _note_page_error(
        self, page: Page, stage: str, exception: BaseException
    ) -> None:
        if isinstance(exception, CloseSpider):
            page.closes_spider = True
        elif page.error is None and not isinstance(exception, HttpError):
            page.error = self._describe_error(stage, exception)

    @guarded
    def output_finished(self, record: RequestRecord | None) -> None:
        """Nothing more will come from a callback or errback."""
        if record is None:
            return
        record.is_active = False
        page = record.page
        if page is None or page.is_finished:
            return
        for item in self._items_to_engine.take_page(page):
            item.outcome = ItemOutcome.FILTERED
            page.n_items_open -= 1
        for child in page.yielded.values():
            self._close(child, State.YIELDED)
        page.yielded.clear()
        page.is_finished = True
        self._settle_if_complete(page)

    @guarded
    def spider_error(self, failure: Failure, response: Any) -> None:
        """Save an error of start(), or of an errback after a failed download.

        The spider middlewares report errors that belong to a page. But Scrapy
        does not tell them if the same exception object is raised again.
        """
        if failure.value is None:
            return
        if isinstance(response, Response):
            page = self._pages.get(response)
            if page is not None and not page.is_finished:
                self.callback_failed(response, failure.value)
                self.output_finished(page.request)
            return
        record = current_request.get()
        if record is not None and record.decision.record is RecordLevel.NONE:
            return
        stage = "start" if response is None else "errback"
        error = self._describe_error(stage, failure.value)
        self._journal.save_error(error, None if response is None else record)

    def _create_page(
        self,
        page_id: int,
        response: Response,
        record: RequestRecord,
    ) -> Page:
        is_on_disk = isinstance(response, BodyFileResponse)
        body = None if is_on_disk else response.body
        problem = self._policy.body_problem(
            content_type(response),
            len(body or b""),
            is_text=isinstance(response, TextResponse),
        )
        body_state = initial_body_state(problem, record.decision.body)
        if is_on_disk or record.decision.record not in LEVELS_WITH_DATA:
            body_state = BodyState.OFF
        has_data = record.decision.record in LEVELS_WITH_DATA
        return Page(
            id=page_id,
            request=record,
            url=self._redactor.url(response.url),
            status=response.status,
            response_class=response_class_name(response),
            encoding=encoding(response),
            body=body if body_state is BodyState.SAVED else None,
            body_size=len(body or b""),
            body_state=body_state,
            t_received=self._now(),
            headers=headers_to_text(response.headers) if has_data else None,
            is_for_callback=record.is_scheduled,
        )

    def _bytes_in_queue(self) -> int:
        return 0 if self._writer is None else self._writer.queued_bytes

    def _settle_if_complete(self, page: Page) -> None:
        if page.is_finished and page.n_items_open == 0:
            self._settle(page)

    def _settle(self, page: Page) -> None:
        """Decide what to keep of a page, save that, and forget the page."""
        if page.request.page is None:
            return
        page.reasons = failure_reasons(page, self._config.empty_is_failure)
        is_good = page.is_finished and page.has_started and not page.reasons
        is_example = is_good and self._selector.is_among_first(page)
        self._check_limit()
        level = self._level(page.request.decision)
        level = self._selector.level(page, level, is_example)
        keeps_body = self._selector.keeps_body(page, is_example)
        if self._limit_drops_body(page):
            # A replay needs the bodies of its inline requests as well.
            for each in (page, *page.inline_pages):
                self._drop_body(each)
        self._save_settled(page, level, keeps_body)
        for inline_page in page.inline_pages:
            # A request with a level of its own keeps it.
            own = self._level(inline_page.request.decision)
            inline_level = level if own is RecordLevel.FAILURES else own
            self._save_settled(inline_page, inline_level, keeps_body)
        page.inline_pages.clear()

    def _save_settled(self, page: Page, level: RecordLevel, keeps_body: bool) -> None:
        self._bodies.release(page)
        if not keeps_body and page.body_state is BodyState.SAVED:
            page.body_state = BodyState.SAMPLED_OUT
        record = page.request
        # Without this, the page and its request would keep each other in memory.
        record.page = None
        record.is_active = False
        record.state = State.DONE
        self._forget(record)
        if level is not RecordLevel.NONE or record.is_saved:
            self._journal.save_request(record)
        if level is RecordLevel.NONE:
            is_selected = record.decision.record is not RecordLevel.NONE
            name = "only_counted" if is_selected else "not_selected"
            self._count(f"requests_{name}", 1 + len(page.dropped_requests))
            return
        for dropped in page.dropped_requests:
            self._journal.save_request(dropped)
            self._journal.save_parents(dropped)
        self._journal.save_page(page, level, self._now())
        self._journal.save_parents(record)
        is_good = page.has_started and page.is_finished and not page.reasons
        if is_good and page.input and page.body_state is BodyState.SAVED:
            self._good_callbacks.add(record.callback)

    # Items

    @guarded
    def item_yielded(self, record: RequestRecord | None, item: Any) -> None:
        if _is_ignored(record):
            return
        page = None if record is None else record.page
        position = 0 if page is None else page.n_items
        item_record = self._create_item(record, item, position)
        if page is not None:
            page.n_items += 1
        self._items_to_engine.add(item, item_record)

    @guarded
    def item_passed(self, record: RequestRecord | None, item: Any) -> None:
        """An item got through the spider middlewares."""
        if _is_ignored(record):
            return
        item_record = self._items_to_engine.take(item)
        if item_record is None:
            # Another middleware made it, so only its page is known.
            item_record = self._create_item(record, item, None)
        self._items_to_pipelines.add(item, item_record)

    @guarded
    def item_enters_pipelines(self, item: Any) -> None:
        item_record = self._items_to_pipelines.take(item)
        if item_record is None and _is_ignored(current_request.get()):
            current_item.set(None)
            return
        if item_record is None:
            # It comes from start(), which has no page.
            item_record = self._create_item(None, item, None)
        item_record.t_pipelines = monotonic()
        current_item.set(item_record)

    @guarded
    def item_scraped(self, item: Any) -> None:
        item_record = current_item.get()
        if (
            self._has_pipelines
            and item_record is not None
            and item_record.data is not None
        ):
            final = self._encoder.item(item)
            if final != item_record.data:
                item_record.final = final
        self._finish_item(ItemOutcome.SCRAPED)

    @guarded
    def item_dropped(self, exception: Exception) -> None:
        self._finish_item(ItemOutcome.DROPPED, exception)

    @guarded
    def item_error(self, failure: Failure) -> None:
        error = failure.value
        self._finish_item(ItemOutcome.ERROR, error)
        item_record = current_item.get()
        if error is None or item_record is None:
            return
        if self._level_of(item_record) is not RecordLevel.NONE:
            request, page = item_record.request, item_record.page
            details = self._describe_error("pipeline", error)
            self._journal.save_error(details, request, page)

    def _create_item(
        self, record: RequestRecord | None, item: Any, position: int | None
    ) -> ItemRecord:
        decision = self._policy.decide() if record is None else record.decision
        item_class = type(item).__name__
        fields = dict(ItemAdapter(item)) if ItemAdapter.is_item(item) else {}
        dropped: list[str] = []
        if position is not None:
            function = _function_that_yields(record)
            self._field_stats.add(function, item_class, fields)
            if record is not None:
                dropped = self._watcher.lost_fields(
                    record.id, function, item_class, fields
                )
            if monotonic() >= self._save_field_stats_at:
                # Now and then, because the process can be killed.
                self._save_field_stats()
                self._save_field_stats_at = monotonic() + SECONDS_BETWEEN_FIELD_STATS
        required = self._policy.required_fields(decision, item_class)
        missing = sorted(n for n in required if is_empty_value(fields.get(n)))
        has_data = decision.record in LEVELS_WITH_DATA
        item_record = ItemRecord(
            page=None if record is None else record.page,
            request=record,
            position=position,
            item_class=item_class,
            data=self._encoder.item(item) if has_data else None,
            missing=missing,
            dropped=[name for name in dropped if name not in missing],
        )
        if item_record.page is not None:
            item_record.page.items.append(item_record)
            item_record.page.n_items_open += 1
        return item_record

    def _finish_item(
        self, outcome: ItemOutcome, error: BaseException | None = None
    ) -> None:
        item = current_item.get()
        if item is None or item.outcome is not None:
            return
        item.outcome = outcome
        if error is not None:
            item.reason = f"{type(error).__name__}: {self._message_of(error)}"
        if item.t_pipelines is not None:
            item.pipeline_ms = (monotonic() - item.t_pipelines) * 1000
        page = item.page
        if page is None:
            self._save_item_without_page(item)
            return
        if outcome is ItemOutcome.DROPPED:
            page.reasons.add(Reason.ITEM_DROPPED)
        elif outcome is ItemOutcome.ERROR:
            page.reasons.add(Reason.ITEM_ERROR)
        page.n_items_open -= 1
        self._settle_if_complete(page)

    def _save_item_without_page(self, item: ItemRecord) -> None:
        level = self._level_of(item)
        if level is RecordLevel.FAILURES:
            is_good = item.outcome is ItemOutcome.SCRAPED and not (
                item.missing or item.dropped
            )
            level = RecordLevel.NONE if is_good else RecordLevel.FULL
        if level is RecordLevel.NONE:
            self._count("items_only_counted")
        else:
            self._journal.save_item(item, level)

    def _level_of(self, item: ItemRecord) -> RecordLevel:
        if item.request is None:
            return self._level(self._policy.decide())
        return self._level(item.request.decision)

    # Helpers

    @property
    def _buffer_size(self) -> int:
        return self._config.buffer_mb * 1024 * 1024

    def _now(self) -> float:
        return monotonic() - self._started_at

    def _count(self, name: str, count: int = 1) -> None:
        self._crawler.stats.inc_value(f"blackbox/{name}", count)

    def _message_of(self, error: BaseException) -> str:
        return error_message(error, self._redactor)

    def _describe_error(self, stage: str, error: BaseException) -> ErrorText:
        """Copy the text of an exception, which must not be kept itself."""
        try:
            lines = "".join(traceback.format_exception(error))
        except Exception:
            lines = ""
        return ErrorText(
            stage=stage,
            type=type(error).__name__,
            message=self._message_of(error),
            # The end is the most useful part.
            traceback=self._redactor.text(last_words(lines))[-MAX_ERROR_LENGTH:],
            t=self._now(),
        )


def _is_next_attempt(request: Request, previous: RequestRecord) -> bool:
    """Whether an unscheduled request takes over from an earlier one.

    Scrapy sets the same parent for a retry and for a new request that somebody made
    with ``response.follow`` or ``request.replace``, also while the other one runs.
    """
    if previous.is_scheduled or previous.page is not None:
        # The scheduler would get the next attempt, or none is needed.
        return False
    is_counted = (
        _count_in_meta(request, "retry_times") > previous.retry_times
        or _count_in_meta(request, "redirect_times") > previous.redirect_times
    )
    # A downloader middleware can also answer with another request.
    has_ended = previous.http_status is not None or previous.error_type is not None
    return is_counted or has_ended


def _count_in_meta(request: Request, name: str) -> int:
    value = request.meta.get(name, 0)
    return value if isinstance(value, int) else 0


def _depth_of(request: Request) -> int | None:
    depth = request.meta.get("depth")
    return depth if isinstance(depth, int) else None


def _is_ignored(record: RequestRecord | None) -> bool:
    """Whether the items of a request do not matter."""
    return record is not None and record.decision.record is RecordLevel.NONE


def _deactivate(record: RequestRecord, result: T) -> T:
    record.is_active = False
    return result


def _function_that_yields(record: RequestRecord | None) -> str:
    """The callback or errback whose items are counted together."""
    if record is None:
        return ""
    is_parsed = record.page is not None and record.page.has_started
    return record.callback if is_parsed else (record.errback or "")
