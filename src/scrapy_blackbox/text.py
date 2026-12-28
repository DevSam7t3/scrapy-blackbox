"""Prepares recorded data for people.

A recording holds text from other people's websites. It must not control the
terminal, or look like a line that a command printed.
"""

from __future__ import annotations

import json
import math
import re
from base64 import b64decode
from datetime import timedelta
from typing import Any

from scrapy_blackbox.codec import NOT_SAVED, TYPE, VALUE, is_empty
from scrapy_blackbox.source_code import LIBRARY_FOLDER

MAX_VALUE_LENGTH = 100


def printable(text: str) -> str:
    """Replace the characters that could control the terminal."""
    return "".join(c if c.isprintable() or c in "\n\t" else "\ufffd" for c in text)


def one_line(text: str) -> str:
    return printable(" ".join(text.split()))


def shorten(text: str, length: int = MAX_VALUE_LENGTH) -> str:
    text = one_line(text)
    return text if len(text) <= length else f"{text[:length]}..."


def columns(rows: list[list[str]], indent: str = "") -> str:
    """Align the cells of each column."""
    rows = [[one_line(cell) for cell in row] for row in rows]
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    lines = (
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        for row in rows
    )
    return "\n".join((indent + line).rstrip() for line in lines)


def json_text(data: Any) -> str:
    return json.dumps(without_special_numbers(data), indent=2)


def without_special_numbers(data: Any) -> Any:
    """JSON has no NaN and no infinity, although Python writes them."""
    if isinstance(data, float) and not math.isfinite(data):
        return str(data)
    if isinstance(data, list):
        return [without_special_numbers(element) for element in data]
    if isinstance(data, dict):
        return {name: without_special_numbers(value) for name, value in data.items()}
    return data


def size_text(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


def duration_text(seconds: float | None) -> str:
    return "" if seconds is None else str(timedelta(seconds=round(seconds)))


def value_text(encoded: Any) -> str:
    """A saved value in one line. See ``codec`` for the form of the data."""
    if is_empty(encoded):
        return "(empty)"
    value = without_tags(encoded)
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return shorten(text)


def without_tags(data: Any) -> Any:
    """Replace the type tags of ``codec`` by something that people can read."""
    if isinstance(data, list):
        return [without_tags(element) for element in data]
    if not isinstance(data, dict):
        return data
    if TYPE not in data:
        return {name: without_tags(value) for name, value in data.items()}
    if data[TYPE] in (NOT_SAVED, "hash"):
        return f"({data[TYPE]}: {data[VALUE]})"
    if data[TYPE] == "bytes":
        return f"({len(b64decode(data[VALUE]))} bytes)"
    return without_tags(data[VALUE])


_LIBRARY = re.compile(rf'  File "(<frozen |[^"]*{LIBRARY_FOLDER})', re.IGNORECASE)


def own_frames(traceback: str) -> str:
    """Leave out the frames of a traceback that are not in the project."""
    kept: list[str] = []
    has_own_frame = is_in_library = False
    for line in traceback.splitlines(keepends=True):
        if line.startswith('  File "'):
            is_in_library = _LIBRARY.match(line) is not None
            has_own_frame |= not is_in_library
        elif not line.startswith("    "):
            # The end of the frames, such as the error itself.
            is_in_library = False
        if not is_in_library:
            kept.append(line)
    return "".join(kept) if has_own_frame else traceback


def decode_body(body: bytes, encoding: str | None) -> str:
    """Decode a body. The encoding comes from a website, so it can be nonsense."""
    try:
        return body.decode(encoding or "utf-8", "replace")
    except (LookupError, ValueError):
        return body.decode("utf-8", "replace")
