"""Copies the text of errors into a recording."""

from __future__ import annotations

from scrapy_blackbox.redact import REDACTED, Redactor

# Cleaning a longer text would block the crawl.
MAX_LENGTH_TO_CLEAN = 200_000

# The longest error message or traceback that is saved.
MAX_ERROR_LENGTH = 20_000


def error_message(error: BaseException, redactor: Redactor) -> str:
    """The text of an exception, without secrets."""
    try:
        text = str(error)
    except Exception:
        return "The error has no readable text."
    return redactor.text(first_words(text))[:MAX_ERROR_LENGTH]


def first_words(text: str) -> str:
    """The start of a text that is too long to clean as a whole.

    A cut can split a URL, and then its secrets are not recognised. So the word at
    the cut is left out.
    """
    if len(text) <= MAX_LENGTH_TO_CLEAN:
        return text
    words = text[:MAX_LENGTH_TO_CLEAN].rsplit(maxsplit=1)
    return words[0] if len(words) == 2 else REDACTED


def last_words(text: str) -> str:
    """The end of a text that is too long to clean as a whole."""
    if len(text) <= MAX_LENGTH_TO_CLEAN:
        return text
    words = text[-MAX_LENGTH_TO_CLEAN:].split(maxsplit=1)
    return words[1] if len(words) == 2 else REDACTED
