"""Saves less and less when the recording of a run becomes too large."""

from __future__ import annotations

from enum import IntEnum


class LimitStep(IntEnum):
    """What is no longer saved. Each step includes the ones before it.

    Good pages stop first, so that a failure late in a long run still fits.
    """

    NOTHING = 0
    GOOD_BODIES = 1
    GOOD_REQUESTS = 2
    ALL_BODIES = 3
    EVERYTHING = 4


# The share of BLACKBOX_MAX_RUN_MB at which each step starts, in percent.
STARTS_AT = {
    LimitStep.GOOD_BODIES: 60,
    LimitStep.GOOD_REQUESTS: 80,
    LimitStep.ALL_BODIES: 100,
    LimitStep.EVERYTHING: 120,
}

DESCRIPTIONS = {
    LimitStep.GOOD_BODIES: "bodies of good pages",
    LimitStep.GOOD_REQUESTS: "good requests, which are now only counted",
    LimitStep.ALL_BODIES: "any bodies",
    LimitStep.EVERYTHING: "anything",
}


def limit_step(size: int, max_size: int) -> LimitStep:
    """The step for a recording of this size, in bytes."""
    reached = [
        step for step, percent in STARTS_AT.items() if size * 100 >= max_size * percent
    ]
    return max(reached, default=LimitStep.NOTHING)
