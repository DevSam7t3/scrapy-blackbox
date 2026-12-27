from __future__ import annotations

from scrapy_blackbox.commands.why import own_frames

HEADER = "Traceback (most recent call last):\n"
LIBRARY = (
    '  File "/x/lib/python3.13/site-packages/scrapy/a.py", line 1, in f\n    f()\n'
)
PYTHON = '  File "C:\\Python\\Lib\\site-packages\\b.py", line 1, in g\n    g()\n'
OWN = '  File "/home/me/shop/spiders.py", line 5, in parse\n    int("x")\n'
ERROR = "ValueError: bad\n"


def test_library_frames_are_left_out() -> None:
    assert own_frames(HEADER + LIBRARY + PYTHON + OWN + ERROR) == HEADER + OWN + ERROR


def test_the_error_stays_if_a_library_raised_it() -> None:
    assert own_frames(HEADER + OWN + LIBRARY + ERROR) == HEADER + OWN + ERROR


def test_a_traceback_without_own_frames_stays_complete() -> None:
    assert own_frames(HEADER + LIBRARY + ERROR) == HEADER + LIBRARY + ERROR
    assert own_frames("") == ""
