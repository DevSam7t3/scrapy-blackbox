"""Writes data so that a browser reads exactly what the recording has."""

from __future__ import annotations

import json
import re
import zlib
from base64 import b64encode
from typing import Any

from scrapy_blackbox.text import decode_body, without_special_numbers

# JavaScript rounds larger numbers.
MAX_SAFE_INTEGER = 2**53 - 1

# These change the direction of text, so it could look like something else.
_DIRECTION_MARKS = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def json_in_html(data: Any) -> str:
    """JSON that cannot end the element it is in, whatever text it holds."""
    text = json.dumps(without_special_numbers(data), separators=(",", ":"))
    for character in "<>&":
        text = text.replace(character, f"\\u{ord(character):04x}")
    return text


def for_browser(data: Any) -> Any:
    """Replace values that a browser would change or show in another way."""
    if isinstance(data, str):
        return _DIRECTION_MARKS.sub("\ufffd", data)
    if isinstance(data, int) and not isinstance(data, bool):
        return data if abs(data) <= MAX_SAFE_INTEGER else str(data)
    if isinstance(data, list):
        return [for_browser(element) for element in data]
    if isinstance(data, dict):
        return {for_browser(name): for_browser(value) for name, value in data.items()}
    return data


def pack_body(compressed: bytes, encoding: str | None) -> str:
    """The text of a page as compressed UTF-8, in Base64.

    Browsers do not know every encoding that Python knows.
    """
    text = decode_body(zlib.decompress(compressed), encoding)
    return b64encode(zlib.compress(text.encode("utf-8", "replace"))).decode("ascii")
