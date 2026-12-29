"""Chooses a page that lacks a field, and one that has it."""

from __future__ import annotations

import dataclasses
import json
import zlib
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from scrapy_blackbox.codec import TYPE, is_empty
from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.outcomes import BodyState, Reason
from scrapy_blackbox.store.baseline import split_drop_name
from scrapy_blackbox.store.queries import Recording, Row
from scrapy_blackbox.store.reader import RecordingError, open_recording
from scrapy_blackbox.store.runs import Run
from scrapy_blackbox.text import decode_body

# Newer pages first. The last attempt of a request is the one with a page.
PAGES = """
SELECT pages.*, requests.callback, requests.key, requests.method,
    requests.fingerprint
FROM pages JOIN requests ON requests.id = pages.request_id
WHERE pages.is_finished AND pages.callback_ms IS NOT NULL
ORDER BY pages.id DESC
"""

# Of a long list only so many items are used, and together the pages must not be larger.
MAX_ITEMS_OF_PAGE = 10
MAX_SIZE_OF_PAGES = 10_000_000

# So many times more items are asked for, to find those that an earlier run knows.
MANY_MORE = 10

# (callback, item class)
Kind = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Example:
    """A page, and the item from it that has the field or lacks it."""

    run: Run
    # The row of the page, with the callback and the key of its request
    page: Row
    field: str
    # None if the callback yielded no such item
    item_class: str | None
    position: int | None = None
    # As the codec wrote it
    value: Any = None
    # How many items of the page lack the field, and how many there are
    n_lacking: int = 0
    n_items: int = 0
    body: str | None = None
    # All values of the item, and those of the items before and after it on the page
    data: dict[str, Any] = dataclasses.field(default_factory=dict)
    neighbours: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    @property
    def address(self) -> str:
        """What makes it the same page in another run."""
        return str(self.page["key"] or self.page["url"])


def find_bad(
    run: Run,
    earlier_runs: list[Run],
    *,
    field: str | None = None,
    callback: str | None = None,
    request_id: str | None = None,
) -> Example | None:
    """The newest page in the run whose item lacks the field.

    Without a field it is one that must not be empty, or that the run lost. A page
    with a saved body is preferred, and one where every item lacks the field.
    """
    known = _fields_of_kinds([run, *earlier_runs])
    lost = [split_drop_name(name) for name in run.dropped_fields]
    best: Example | None = None
    with open_recording(run.path) as connection:
        recording = Recording(connection)
        for page in map(dict, connection.execute(PAGES)):
            if request_id not in (None, page["request_id"]):
                continue
            names = (None, page["callback"], callback_text(page["callback"]))
            if callback not in names:
                continue
            items = _items(recording, page)
            for name, item_class in _fields_to_try(field, items, lost, names[-1]):
                fitting = [i for i in items if item_class in (None, i.item_class)]
                examples = _all_lacking(run, page, fitting, name, known)
                if not examples:
                    continue
                example = _with_body(recording, examples[0])
                if _is_best(example):
                    return example
                if best is None or _usefulness(example) > _usefulness(best):
                    best = example
    return best


def _fields_to_try(
    field: str | None,
    items: list[_Item],
    lost: list[tuple[str, str, str]],
    callback: str,
) -> list[tuple[str, str | None]]:
    """Fields that should not be empty, each with the item class that has it."""
    if field:
        return [(field, None)]
    required = [(name, item.item_class) for item in items for name in item.missing]
    return [
        *required[:1],
        *((name, kind) for where, kind, name in lost if where == callback),
    ]


def find_good(bad: Example, earlier_runs: list[Run]) -> tuple[Example | None, bool]:
    """A page with the field, and whether it has the same item in an earlier run.

    Any other item of the callback will do, if there is none. One from the same run is
    best, since the site was the same then, such as another one on the same page.
    """
    for run in earlier_runs:
        if (example := _same_item(run, bad)) is not None:
            return example, True
    for run in (bad.run, *earlier_runs):
        if (example := _similar_item(run, bad)) is not None:
            return example, False
    return None, False


def more_bad(
    bad: Example, earlier_runs: list[Run], limit: int
) -> list[tuple[Example, Any]]:
    """Other items with the same problem, with the value that an earlier run knows."""
    known = _fields_of_kinds([bad.run, *earlier_runs])

    def choose(page: Row, items: list[_Item]) -> list[Example]:
        fitting = [i for i in items if bad.item_class in (None, i.item_class)]
        return _all_lacking(bad.run, page, fitting, bad.field, known)

    found = _more(bad, choose, limit * MANY_MORE)
    cache: Cache = {}
    known_values = []
    n_known = 0
    for example in found:
        # When there are enough, the others only take time.
        is_enough = n_known >= limit
        value = None if is_enough else _known_value(example, earlier_runs, cache)
        n_known += value is not None
        known_values.append((example, value))
    # Those that an earlier run knows prove the most.
    known_values.sort(key=lambda entry: entry[1] is None)
    chosen = known_values[:limit]
    loaded = _with_bodies(bad.run, [example for example, _ in chosen])
    return list(zip(loaded, [value for _, value in chosen], strict=False))


def more_good(bad: Example, limit: int) -> list[Example]:
    """Items of the same run and callback that have the field."""

    def choose(page: Row, items: list[_Item]) -> list[Example]:
        return _all_filled(bad.run, page, items, bad)

    return _with_bodies(bad.run, _more(bad, choose, limit))


def _more(
    bad: Example, choose: Callable[[Row, list[_Item]], list[Example]], limit: int
) -> list[Example]:
    """Items from the bad page and others of its callback whose body is saved.

    Each page only gives some of them, so that a long list is not all there is.
    """
    found: list[Example] = []
    own = (bad.page["request_id"], bad.position)
    with open_recording(bad.run.path) as connection:
        recording = Recording(connection)
        for page in map(dict, connection.execute(PAGES)):
            if len(found) >= limit:
                break
            is_same_callback = page["callback"] == bad.page["callback"]
            if is_same_callback and page["body_state"] == BodyState.SAVED:
                found += [
                    example
                    for example in choose(page, _items(recording, page))
                    if (page["request_id"], example.position) != own
                ][:MAX_ITEMS_OF_PAGE]
    return found[:limit]


def _with_bodies(run: Run, examples: list[Example]) -> list[Example]:
    """The examples with their pages, until these are too large together."""
    loaded: list[Example] = []
    bodies: dict[str, str | None] = {}
    with open_recording(run.path) as connection:
        recording = Recording(connection)
        for example in examples:
            key = example.page["request_id"]
            if key not in bodies:
                if sum(len(body or "") for body in bodies.values()) > MAX_SIZE_OF_PAGES:
                    break
                bodies[key] = _with_body(recording, example).body
            loaded.append(replace(example, body=bodies[key]))
    return loaded


def _known_value(example: Example, earlier_runs: list[Run], cache: Cache) -> Any:
    for run in earlier_runs:
        for page in _same_pages(run, example, cache):
            item = _find_same(example, page)
            if item is not None and not is_empty(item.data.get(example.field)):
                return item.data[example.field]
    return None


@dataclass(frozen=True, slots=True)
class _Item:
    item_class: str
    position: int
    data: dict[str, Any]
    missing: list[str]


def _items(recording: Recording, page: Row) -> list[_Item]:
    """The items that the callback yielded, if their values were saved."""
    found = []
    for row in recording.items({"id": page["request_id"]}, page):
        if row["position"] is None or row["data_json"] is None:
            continue
        data = json.loads(row["data_json"])
        # Without this it is another object than an item.
        if isinstance(data, dict) and TYPE not in data:
            missing = json.loads(row["missing_json"] or "[]")
            found.append(_Item(row["item_class"], row["position"], data, missing))
    return found


def _fields_of_kinds(runs: Iterable[Run]) -> dict[Kind, set[str]]:
    """The fields that were ever filled, for each callback and item class."""
    known: dict[Kind, set[str]] = {}
    for run in runs:
        for kind, counts in run.fill_counts.items():
            filled = {name for name, count in counts.filled.items() if count}
            known.setdefault(kind, set()).update(filled)
    return known


def _all_lacking(
    run: Run, page: Row, items: list[_Item], field: str, known: dict[Kind, set[str]]
) -> list[Example]:
    """An example for each item of the page that lacks the field.

    Other kinds of items never have it, and that is no problem.
    """

    def should_have(item: _Item) -> bool:
        usual = known.get((page["callback"], item.item_class), set())
        return field in {*item.data, *item.missing, *usual}

    candidates = [item for item in items if should_have(item)]
    lacking = [item for item in candidates if is_empty(item.data.get(field))]
    if lacking:
        n_lacking, n_items = len(lacking), len(candidates)
        examples = _examples(run, page, field, lacking, items)
        return [replace(e, n_lacking=n_lacking, n_items=n_items) for e in examples]
    yields_field = any(
        name == page["callback"] and field in fields
        for (name, _), fields in known.items()
    )
    has_no_item = bool(
        {Reason.EMPTY_OUTPUT, Reason.CALLBACK_ERROR}
        & set(json.loads(page["reasons_json"] or "[]"))
    )
    if not items and yields_field and has_no_item:
        return [Example(run, page, field, None)]
    return []


def _usefulness(example: Example) -> tuple[bool, bool]:
    return example.body is not None, example.n_lacking == example.n_items


def _is_best(example: Example) -> bool:
    return all(_usefulness(example)) and example.item_class is not None


def _with_body(recording: Recording, example: Example) -> Example:
    compressed = recording.body(example.page)
    if compressed is None:
        return example
    text = decode_body(zlib.decompress(compressed), example.page["encoding"])
    return replace(example, body=text)


def _examples(
    run: Run, page: Row, field: str, chosen: list[_Item], items: list[_Item]
) -> list[Example]:
    """Examples for the first of the chosen items, with their neighbours."""
    by_class: dict[str, list[_Item]] = {}
    numbers = {}
    for item in items:
        same_class = by_class.setdefault(item.item_class, [])
        numbers[item.position] = len(same_class)
        same_class.append(item)
    found = []
    for item in chosen[:MAX_ITEMS_OF_PAGE]:
        number, same_class = numbers[item.position], by_class[item.item_class]
        neighbours = same_class[max(0, number - 1) : number + 2]
        found.append(
            Example(
                run,
                page,
                field,
                item.item_class,
                item.position,
                value=item.data.get(field),
                data=item.data,
                neighbours=[each.data for each in neighbours if each is not item],
            )
        )
    return found


@dataclass(frozen=True, slots=True)
class _EarlierPage:
    """The items of a page in an earlier run."""

    page: Row
    items: list[_Item]
    # How many items have a value, for each class, field and value
    counts: Counter[tuple[str, str, str]]


# For the file of a run and the request of a page. A list has many items on one page.
Cache = dict[tuple[Path, str], list[_EarlierPage]]


def _same_item(run: Run, bad: Example) -> Example | None:
    """The same item on the same page in another run, if it has the field there."""
    for page in _same_pages(run, bad, {}):
        item = _find_same(bad, page)
        if item is None or is_empty(item.data.get(bad.field)):
            continue
        examples = _examples(run, page.page, bad.field, [item], page.items)
        try:
            (example,) = _with_bodies(run, examples)
        except RecordingError:
            # A damaged recording must not hide the others.
            return None
        if example.body is not None:
            return example
    return None


def _same_pages(run: Run, bad: Example, cache: Cache) -> list[_EarlierPage]:
    """What another run knows about the page, its newest version first."""
    key = (run.path, bad.page["request_id"])
    if key not in cache:
        try:
            with open_recording(run.path) as connection:
                cache[key] = _read_same_pages(Recording(connection), bad)
        except RecordingError:
            # A damaged recording must not hide the others.
            cache[key] = []
    return cache[key]


def _read_same_pages(recording: Recording, bad: Example) -> list[_EarlierPage]:
    requests, is_same_page = recording.find([bad.address])
    found = []
    for request in reversed(requests) if is_same_page else []:
        last = recording.last_attempt(request)
        page = recording.page(last)
        if page is None or not _is_same_request(last, bad.page):
            continue
        page |= {name: last[name] for name in ("callback", "key")}
        items = _items(recording, page)
        counts = Counter(
            (item.item_class, name, json.dumps(value))
            for item in items
            for name, value in item.data.items()
        )
        found.append(_EarlierPage(page, items, counts))
    return found


def _is_same_request(request: Row, page: Row) -> bool:
    """Many requests can have the same URL and different bodies."""
    if request["key"] is not None or request["fingerprint"] == page["fingerprint"]:
        return True
    return bool(request["method"] == page["method"] == "GET")


def _find_same(bad: Example, page: _EarlierPage) -> _Item | None:
    """The item with the most values of the bad one that only it has."""
    fitting = [i for i in page.items if bad.item_class in (None, i.item_class)]
    if len(fitting) == 1 and not bad.neighbours:
        return fitting[0]
    if all(map(is_empty, bad.data.values())):
        # The bad page has no item, or only an empty one, so any with the field will do.
        return next((i for i in fitting if not is_empty(i.data.get(bad.field))), None)
    # Only the values that a single item has
    telling = {
        name: value
        for name, value in bad.data.items()
        if name != bad.field
        and not is_empty(value)
        and page.counts[bad.item_class or "", name, json.dumps(value)] == 1
    }

    def count_equal(item: _Item) -> int:
        return sum(item.data.get(name) == value for name, value in telling.items())

    best = max(fitting, key=count_equal, default=None)
    return best if best is not None and count_equal(best) else None


def _similar_item(run: Run, bad: Example) -> Example | None:
    """Any item with the field, on the bad page itself or on another one."""
    try:
        with open_recording(run.path) as connection:
            recording = Recording(connection)
            if run is bad.run and (example := _filled(recording, run, bad.page, bad)):
                return example
            for page in map(dict, connection.execute(PAGES)):
                if page["callback"] == bad.page["callback"] and (
                    example := _filled(recording, run, page, bad)
                ):
                    return example
    except RecordingError:
        pass
    return None


def _filled(recording: Recording, run: Run, page: Row, bad: Example) -> Example | None:
    """The page as an example, if an item has the field and the body is saved."""
    examples = _all_filled(run, page, _items(recording, page), bad)
    if not examples:
        return None
    example = _with_body(recording, examples[0])
    return None if example.body is None else example


def _all_filled(run: Run, page: Row, items: list[_Item], bad: Example) -> list[Example]:
    filled = [
        item
        for item in items
        if bad.item_class in (None, item.item_class)
        and not is_empty(item.data.get(bad.field))
    ]
    return _examples(run, page, bad.field, filled, items)
