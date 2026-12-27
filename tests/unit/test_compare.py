from __future__ import annotations

from typing import Any

import pytest

from scrapy_blackbox.replay.compare import Outcome, compare_items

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
