from __future__ import annotations

from typing import Any

import pytest

from scrapy_blackbox.replay.compare import (
    FieldChoice,
    Outcome,
    compare_items,
    compare_requests,
)

FULL = {"name": "Relay", "price": "9.50"}
NO_PRICE = {"name": "Relay", "price": None}
NO_NAME = {"name": "", "price": "9.50"}
UNSAVED = {"image": {"$type": "not saved", "value": "its type is a:B"}}
LOOKS_UNSAVED = {"text": '"$type": "not saved"'}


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


@pytest.mark.parametrize(
    ("recorded", "n_recorded", "replayed", "outcome"),
    [
        (["a", "b"], 2, ["b", "a"], Outcome.SAME),
        (["a", "b"], 2, ["a"], Outcome.BROKEN),
        (["a"], 1, ["b"], Outcome.CHANGED),
        (["a"], 1, ["a", "b"], Outcome.CHANGED),
        ([], 0, ["a"], Outcome.FIXED),
        # Only the number is known.
        (None, 2, ["x", "y"], Outcome.SAME),
        (None, 2, ["x"], Outcome.BROKEN),
    ],
)
def test_followed_requests(
    recorded: list[str] | None, n_recorded: int, replayed: list[str], outcome: Outcome
) -> None:
    comparison = compare_requests(compare_items([], []), recorded, n_recorded, replayed)

    assert comparison.outcome is outcome


def test_fewer_requests_matter_more_than_a_repaired_field() -> None:
    items = compare_items([NO_PRICE], [FULL])

    assert compare_requests(items, None, 3, []).outcome is Outcome.BROKEN
