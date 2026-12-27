from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from scrapy_blackbox.codec import Encoder
from scrapy_blackbox.commands.text import (
    columns,
    json_text,
    one_line,
    own_frames,
    printable,
    size_text,
    value_text,
)
from scrapy_blackbox.redact import Redactor

HEADER = "Traceback (most recent call last):\n"
LIBRARY = (
    '  File "/x/lib/python3.13/site-packages/scrapy/a.py", line 1, in f\n    f()\n'
)
WINDOWS = '  File "C:\\Python313\\Lib\\json\\b.py", line 1, in g\n    g()\n'
OWN = '  File "/home/me/lib/spiders.py", line 5, in parse\n    int("x")\n'
ERROR = "ValueError: bad\n"
DURING = "\nDuring handling of the above exception, another exception occurred:\n\n"


def test_library_frames_are_left_out() -> None:
    assert own_frames(HEADER + LIBRARY + WINDOWS + OWN + ERROR) == HEADER + OWN + ERROR


def test_the_error_stays_if_a_library_raised_it() -> None:
    assert own_frames(HEADER + OWN + LIBRARY + ERROR) == HEADER + OWN + ERROR


def test_errors_that_follow_each_other_stay_apart() -> None:
    first = HEADER + OWN + LIBRARY + ERROR
    second = HEADER + LIBRARY + OWN + "KeyError: 'price'\n"

    assert own_frames(first + DURING + second) == (
        HEADER + OWN + ERROR + DURING + HEADER + OWN + "KeyError: 'price'\n"
    )


def test_a_traceback_without_own_frames_stays_complete() -> None:
    assert own_frames(HEADER + LIBRARY + ERROR) == HEADER + LIBRARY + ERROR
    assert own_frames("") == ""


def test_text_cannot_control_the_terminal_or_forge_a_line() -> None:
    text = "bad \x1b]0;title\x07\r\n\u2028Result: all is well\x9b"

    assert "\n" not in one_line(text)
    assert all(c.isprintable() for c in one_line(text))
    assert all(c.isprintable() or c == "\n" for c in printable(text))
    assert "\x1b" not in columns([["a", text], ["b", "c"]])


def test_columns_are_aligned() -> None:
    assert columns([["a", "bb", "c"], ["aaa", "b", ""]], "  ") == (
        "  a    bb  c\n  aaa  b"
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "(empty)"),
        ("", "(empty)"),
        ((), "(empty)"),
        (0, "0"),
        ("a\n  b", "a b"),
        (Decimal("9.50"), "9.50"),
        (date(2026, 12, 27), "2026-12-27"),
        (("ü", 1), '["ü", 1]'),
        ({"a": Decimal(1)}, '{"a": "1"}'),
        (b"abc", "(3 bytes)"),
        (object(), "(not saved: its type is builtins:object)"),
        ("a" * 101, "a" * 100 + "..."),
    ],
    ids=repr,
)
def test_values_are_shown_without_the_form_they_are_saved_in(
    value: Any, expected: str
) -> None:
    encoded = Encoder(Redactor()).fields({"field": value}).data["field"]

    assert value_text(encoded) == expected


def test_json_is_valid_for_every_number() -> None:
    def fail(name: str) -> None:
        raise AssertionError(name)

    text = json_text({"a": [float("nan"), float("inf"), 1.5]})

    data = json.loads(text, parse_constant=fail)
    assert data == {"a": ["nan", "inf", 1.5]}


@pytest.mark.parametrize(
    ("size", "text"),
    [(0, "0 B"), (1023, "1023 B"), (2048, "2 KB"), (3 * 2**20, "3.0 MB")],
)
def test_sizes(size: int, text: str) -> None:
    assert size_text(size) == text
