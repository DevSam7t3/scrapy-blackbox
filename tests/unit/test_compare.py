from __future__ import annotations

from typing import Any

import pytest

from scrapy_blackbox.pages import FollowedRequest, RaisedError
from scrapy_blackbox.replay.compare import (
    ALL_FIELDS,
    Comparison,
    FieldChoice,
    Outcome,
    Output,
    compare,
)

FULL = {"name": "Relay", "price": "9.50"}
NO_PRICE = {"name": "Relay", "price": None}
NO_NAME = {"name": "", "price": "9.50"}
UNSAVED = {"image": {"$type": "not saved", "value": "its type is a:B"}}
LOOKS_UNSAVED = {"text": '"$type": "not saved"'}


def compare_items(
    recorded: list[Any], replayed: list[Any], fields: FieldChoice = ALL_FIELDS
) -> Comparison:
    return compare(Output(recorded), Output(replayed), fields)


@pytest.mark.parametrize(
    ("recorded", "replayed", "outcome"),
    [
        ([FULL], [FULL], Outcome.SAME),
        ([], [], Outcome.SAME),
        ([FULL], [FULL | {"price": "8.00"}], Outcome.CHANGED),
        ([FULL], [FULL, FULL], Outcome.CHANGED),
        ([FULL], [NO_PRICE], Outcome.BROKEN),
        ([FULL], [{"name": "Relay"}], Outcome.BROKEN),
        ([FULL], [], Outcome.BROKEN),
        ([FULL, FULL], [FULL], Outcome.BROKEN),
        ([{"stock": 1}], [{"stock": True}], Outcome.CHANGED),
        ([{"a": 1, "b": 2}], [{"b": 2, "a": 1}], Outcome.SAME),
        ([UNSAVED], [UNSAVED], Outcome.UNCERTAIN),
        ([LOOKS_UNSAVED], [LOOKS_UNSAVED], Outcome.SAME),
        ([NO_PRICE], [FULL], Outcome.FIXED),
        ([], [FULL], Outcome.FIXED),
        ([NO_PRICE], [NO_NAME], Outcome.BROKEN),
    ],
)
def test_outcome(
    recorded: list[dict[str, Any]], replayed: list[dict[str, Any]], outcome: Outcome
) -> None:
    assert compare_items(recorded, replayed).outcome is outcome


def test_both_lost_and_gained_fields_are_listed() -> None:
    comparison = compare_items([NO_PRICE], [NO_NAME])

    assert comparison.emptied_fields == ["name"]
    assert comparison.filled_fields == ["price"]


def test_items_that_belong_together_are_compared() -> None:
    """A lost item must not make all items after it look different."""
    recorded: list[Any] = [{"id": n, "price": n * 2} for n in range(5)]
    replayed: list[Any] = [{"id": n, "price": n * 2} for n in range(5) if n != 1]
    replayed[2] = {"id": 3, "price": None}

    comparison = compare_items(recorded, replayed)

    assert comparison.outcome is Outcome.BROKEN
    assert comparison.n_items == (5, 4)
    assert comparison.emptied_fields == ["price"]
    assert comparison.different_items == [
        ({"id": 3, "price": 6}, {"id": 3, "price": None}),
        ({"id": 1, "price": 2}, None),
    ]


def test_many_different_items_are_compared_quickly() -> None:
    recorded = [{"id": number} for number in range(20_000)]

    comparison = compare_items(recorded, [{"id": -n} for n in range(1, 10_000)])

    assert comparison.outcome is Outcome.BROKEN


def test_only_the_chosen_field_counts() -> None:
    fields = FieldChoice(only="name")

    assert compare_items([FULL], [NO_PRICE], fields).outcome is Outcome.SAME
    assert compare_items([FULL], [NO_NAME], fields).outcome is Outcome.BROKEN


def requests(names: str) -> list[FollowedRequest]:
    return [FollowedRequest(name, "no body") for name in names]


@pytest.mark.parametrize(
    ("recorded", "n_recorded", "replayed", "outcome"),
    [
        ("ab", 2, "ba", Outcome.SAME),
        ("ab", 2, "a", Outcome.BROKEN),
        ("a", 1, "b", Outcome.CHANGED),
        ("a", 1, "ab", Outcome.CHANGED),
        ("", 0, "a", Outcome.FIXED),
        # Only the number is known.
        (None, 2, "xy", Outcome.SAME),
        (None, 2, "x", Outcome.BROKEN),
    ],
)
def test_followed_requests(
    recorded: str | None, n_recorded: int, replayed: str, outcome: Outcome
) -> None:
    known = None if recorded is None else requests(recorded)
    before = Output(requests=known, n_requests=n_recorded)

    assert compare(before, Output(requests=requests(replayed))).outcome is outcome


def test_requests_that_differ_in_their_body() -> None:
    pages = [FollowedRequest("POST /search", number) for number in "123"]
    same_page = [FollowedRequest("POST /search", "1")] * 3
    unknown = [FollowedRequest("POST /search", None)] * 3
    before = Output(requests=pages, n_requests=3)

    comparison = compare(before, Output(requests=same_page))

    assert comparison.outcome is Outcome.CHANGED
    assert comparison.has_other_bodies
    assert compare(before, Output(requests=unknown)).outcome is Outcome.SAME


ERROR = RaisedError("ValueError", "boom")
FAILING = frozenset({"error"})
NO_PRICE_YET = frozenset({"missing price"})


@pytest.mark.parametrize(
    ("before", "now", "outcome", "still_fails"),
    [
        # The same error, but one more item.
        (
            Output(error=ERROR, failures=FAILING),
            Output([FULL], error=ERROR, failures=FAILING),
            Outcome.CHANGED,
            True,
        ),
        # No error any more, but nothing else either.
        (
            Output(error=ERROR, failures=FAILING),
            Output(failures=frozenset({"empty_output"})),
            Outcome.CHANGED,
            True,
        ),
        # Another field has a value now, but not the required one.
        (
            Output([{"price": None, "note": None}], failures=NO_PRICE_YET),
            Output([{"price": None, "note": "n"}], failures=NO_PRICE_YET),
            Outcome.CHANGED,
            True,
        ),
        # One field is repaired, and another one is different.
        (
            Output([{"price": "9.50", "note": None}]),
            Output([{"price": "WRONG", "note": "n"}]),
            Outcome.CHANGED,
            False,
        ),
        # Nothing was wrong before.
        (
            Output(requests=requests("a"), n_requests=1),
            Output([{"price": None}], requests=requests("a")),
            Outcome.CHANGED,
            False,
        ),
        (
            Output([NO_PRICE], failures=NO_PRICE_YET),
            Output([FULL]),
            Outcome.FIXED,
            False,
        ),
        (
            Output([NO_PRICE], failures=NO_PRICE_YET),
            Output([NO_PRICE], failures=NO_PRICE_YET),
            Outcome.SAME,
            True,
        ),
    ],
)
def test_a_page_is_only_fixed_if_all_is_well(
    before: Output, now: Output, outcome: Outcome, still_fails: bool
) -> None:
    comparison = compare(before, now)

    assert (comparison.outcome, comparison.still_fails) == (outcome, still_fails)


def test_fewer_requests_matter_more_than_a_repaired_field() -> None:
    before = Output([NO_PRICE], requests=None, n_requests=3)

    assert compare(before, Output([FULL])).outcome is Outcome.BROKEN


def test_the_order_of_items_does_not_matter() -> None:
    items = [{"id": number} for number in range(5)]

    assert compare_items(items, items[::-1]).outcome is Outcome.SAME


def test_a_new_item_does_not_move_all_others() -> None:
    rows = [{"id": number, "price": number or None} for number in range(6)]

    comparison = compare_items(rows[1:], [*rows[2:], {"id": 9, "price": 9}])

    assert comparison.different_items == [(rows[1], {"id": 9, "price": 9})]
