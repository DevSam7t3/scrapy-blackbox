from __future__ import annotations

from typing import Any, cast

from scrapy_blackbox.buffer import BodyBuffer
from scrapy_blackbox.outcomes import BodyState, Reason
from scrapy_blackbox.records import Page


def page(size: int) -> Page:
    unused = cast(Any, None)
    return Page(
        id=1,
        request=unused,
        url="",
        status=200,
        response_class="Response",
        encoding=None,
        body=b"a" * size,
        body_size=size,
        body_state=BodyState.SAVED,
        t_received=0,
        headers=None,
        is_for_callback=True,
    )


def test_the_oldest_bodies_are_dropped_first() -> None:
    buffer = BodyBuffer(100)
    pages = [page(40) for _ in range(4)]

    assert [buffer.add(p, 0) for p in pages] == [0, 0, 1, 1]
    assert [p.body_state for p in pages] == ["buffer_full"] * 2 + ["saved"] * 2
    assert pages[0].body is None


def test_released_bodies_make_room() -> None:
    buffer = BodyBuffer(100)

    for _ in range(10):
        waiting = page(90)
        assert buffer.add(waiting, 0) == 0
        buffer.release(waiting)


def test_the_queue_of_the_writer_shares_the_limit() -> None:
    assert BodyBuffer(100).add(page(50), bytes_elsewhere=60) == 1


def test_pages_that_failed_keep_their_bodies_longer() -> None:
    buffer = BodyBuffer(100)
    failed, *others = pages = [page(40) for _ in range(4)]
    failed.reasons.add(Reason.ITEM_ERROR)

    for each in pages:
        buffer.add(each, 0)

    assert failed.body_state is BodyState.SAVED
    assert [p.body_state for p in others] == ["buffer_full", "buffer_full", "saved"]


def test_failed_pages_may_take_half_as_much_again() -> None:
    buffer = BodyBuffer(100)
    pages = [page(50) for _ in range(4)]
    for each in pages:
        each.reasons.add(Reason.ITEM_ERROR)

    assert [buffer.add(each, 0) for each in pages] == [0, 0, 0, 1]
    assert pages[0].body_state is BodyState.BUFFER_FULL
