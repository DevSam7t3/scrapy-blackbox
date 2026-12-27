from __future__ import annotations

import pytest

from scrapy_blackbox.limits import DESCRIPTIONS, STARTS_AT, LimitStep, limit_step


@pytest.mark.parametrize(
    ("size", "step"),
    [
        (0, LimitStep.NOTHING),
        (599, LimitStep.NOTHING),
        (600, LimitStep.GOOD_BODIES),
        (800, LimitStep.GOOD_REQUESTS),
        (1000, LimitStep.ALL_BODIES),
        (1199, LimitStep.ALL_BODIES),
        (1200, LimitStep.EVERYTHING),
        (10**9, LimitStep.EVERYTHING),
    ],
)
def test_the_step_for_a_size(size: int, step: LimitStep) -> None:
    assert limit_step(size, max_size=1000) is step


def test_later_steps_start_later() -> None:
    percentages = [STARTS_AT[step] for step in sorted(STARTS_AT)]

    assert percentages == sorted(set(percentages))


def test_every_step_can_be_explained() -> None:
    assert set(DESCRIPTIONS) == set(LimitStep) - {LimitStep.NOTHING}
