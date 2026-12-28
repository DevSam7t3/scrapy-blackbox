"""What the recorder remembers while requests, pages and items are in progress."""

from __future__ import annotations

from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from scrapy_blackbox.codec import JsonObject
from scrapy_blackbox.inputs import CallbackInput
from scrapy_blackbox.outcomes import BodyState, ItemOutcome, Kind, Reason, State
from scrapy_blackbox.policy import Decision

# The parents of a request that are kept for when it fails. A spider that follows
# "next page" links can have a chain without end.
MAX_PARENTS = 200

# The stage of an error that did not happen in the spider.
MIDDLEWARE_STAGE = "middleware"


@dataclass(slots=True, eq=False)
class RequestRecord:
    """One request. Each retry and redirect is a request of its own.

    It refers to its parent, so Python keeps the whole chain in memory for as
    long as a request that depends on it is open, and no longer.
    """

    id: int
    # Ids in the recording. The root is None for a request that is the root.
    parent_id: str | None
    root_id: str | None
    parent: RequestRecord | None
    decision: Decision
    url: str
    method: str
    callback: str
    errback: str | None
    kind: Kind
    attempt: int
    depth: int | None
    priority: int
    state: State
    retry_times: int = 0
    redirect_times: int = 0
    fingerprint: str | None = None
    http_status: int | None = None
    error_type: str | None = None
    error_text: str | None = None
    latency: float | None = None
    t_yielded: float | None = None
    t_scheduled: float | None = None
    t_reached: float | None = None
    t_headers: float | None = None
    t_left: float | None = None
    page: Page | None = None
    # Its callback or errback is running, so it can await inline requests.
    is_active: bool = False
    # The names of its cb_kwargs, before any downloader middleware added more.
    own_kwargs: frozenset[str] = frozenset()
    # How often the same request object came by before.
    repeat: int = 0
    shared_id: str | None = None
    is_closed: bool = False
    # The downloader middlewares received it.
    has_started: bool = False
    # False if a callback awaits it, or a component downloads it by itself.
    is_scheduled: bool = True
    # The record of the same object that was open before this one.
    earlier: RequestRecord | None = None
    # For an inline request, the request whose callback awaits it.
    awaited_by: RequestRecord | None = None
    chain_length: int = 1
    is_chain_cut: bool = False
    is_saved: bool = False

    @property
    def row_id(self) -> str:
        """The id in the recording.

        It differs from Scrapy's if a spider yields the same request object again.
        It is not stored, because many requests can wait in the queue.
        """
        if self.shared_id is not None:
            return self.shared_id
        return f"{self.id}-{self.repeat}" if self.repeat else str(self.id)

    def id_for_children(self) -> str:
        """The same id, as one object that all children share."""
        self.shared_id = self.row_id
        return self.shared_id

    def __post_init__(self) -> None:
        if self.parent is None:
            return
        self.chain_length = self.parent.chain_length + 1
        # Cut the chain now and then, so that following it stays cheap.
        if self.chain_length > 2 * MAX_PARENTS:
            ancestor = self
            for _ in range(MAX_PARENTS):
                assert ancestor.parent is not None
                ancestor = ancestor.parent
            ancestor.parent = None
            ancestor.is_chain_cut = True
            self.chain_length = MAX_PARENTS + 1


@dataclass(slots=True, eq=False)
class ItemRecord:
    """An item, from the callback to the end of the pipelines."""

    page: Page | None
    request: RequestRecord | None
    # The place among the items of the callback. None if a middleware made it.
    position: int | None
    item_class: str
    data: JsonObject | None
    # Required fields without a value.
    missing: list[str]
    # Fields without a value that are normally filled.
    dropped: list[str]
    outcome: ItemOutcome | None = None
    reason: str | None = None
    final: JsonObject | None = None
    t_pipelines: float | None = None
    pipeline_ms: float | None = None


@dataclass(slots=True, eq=False)
class Page:
    """A response that got past the downloader middlewares."""

    id: int
    request: RequestRecord
    url: str
    status: int
    response_class: str
    encoding: str | None
    body: bytes | None
    body_size: int
    body_state: BodyState
    t_received: float
    headers: dict[str, list[str]] | None
    # False for the response of an inline request, or of robots.txt.
    is_for_callback: bool
    input: CallbackInput | None = None
    # The callback itself ran, and not only an errback.
    has_started: bool = False
    is_finished: bool = False
    # Its output was read to the end, or to its own error.
    is_complete: bool = False
    # It raised CloseSpider, which is a normal way to stop.
    closes_spider: bool = False
    callback_seconds: float = 0.0
    n_items: int = 0
    n_requests: int = 0
    n_items_open: int = 0
    items: list[ItemRecord] = field(default_factory=list)
    # Requests that the callback yielded and that no middleware passed on yet.
    yielded: dict[int, RequestRecord] = field(default_factory=dict)
    inline_pages: list[Page] = field(default_factory=list)
    # Inline requests that never got an answer, such as one that robots.txt forbids.
    dropped_requests: list[RequestRecord] = field(default_factory=list)
    has_inline_requests: bool = False
    error: ErrorText | None = None
    reasons: set[Reason] = field(default_factory=set)

    @property
    def has_failed(self) -> bool:
        """Whether it is already known that something went wrong."""
        has_problem = any(item.missing or item.dropped for item in self.items)
        return bool(self.reasons or self.error is not None or has_problem)


@dataclass(frozen=True, slots=True)
class ErrorText:
    """The text of an exception. Keeping the exception would keep the response."""

    stage: str
    type: str
    message: str
    traceback: str
    t: float


class ItemsInTransit:
    """Finds the record of an item object between two parts of Scrapy.

    It holds each object, so that Python cannot give its address to another one.
    One object can be yielded several times, so each has a queue.
    """

    def __init__(self) -> None:
        self._records: dict[int, tuple[Any, deque[ItemRecord]]] = {}

    def add(self, item: Any, record: ItemRecord) -> None:
        self._records.setdefault(id(item), (item, deque()))[1].append(record)

    def take(self, item: Any) -> ItemRecord | None:
        """Return the oldest record of the object, and forget it."""
        if id(item) not in self._records:
            return None
        records = self._records[id(item)][1]
        record = records.popleft()
        if not records:
            del self._records[id(item)]
        return record

    def take_page(self, page: Page) -> list[ItemRecord]:
        """Return the records that belong to a page, and forget them."""
        found: list[ItemRecord] = []
        for key, (_, records) in list(self._records.items()):
            of_page = [record for record in records if record.page is page]
            for record in of_page:
                records.remove(record)
            if not records:
                del self._records[key]
            found += of_page
        return found


# The request whose callback or errback is running, for inline requests.
current_request: ContextVar[RequestRecord | None] = ContextVar(
    "blackbox_request", default=None
)

# The item that is going through the pipelines, for the item signals.
current_item: ContextVar[ItemRecord | None] = ContextVar("blackbox_item", default=None)
