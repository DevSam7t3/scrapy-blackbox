"""Removes secrets before anything is saved.

A secret is recognised by its name, such as the parameter ``token`` or the header
``Cookie``. Names are compared without case, and ``-`` equals ``_``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from functools import cache
from typing import Any
from urllib.parse import unquote

REDACTED = "[redacted]"

# Brackets are not allowed in this part of a URL.
REDACTED_CREDENTIALS = "redacted"

SECRET_HEADERS = frozenset(
    {"authorization", "cookie", "proxy_authorization", "set_cookie", "x_api_key"}
)

SECRET_PARAMS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "key",
        "password",
        "secret",
        "signature",
        "token",
    }
)

# "key" is left out, because spiders often use it for harmless values.
SECRET_META_KEYS = (SECRET_PARAMS - {"key"}) | {"cookies", "http_pass", "http_user"}

# A URL inside a parameter of another URL is percent-encoded once more. Nothing
# ordinary is encoded this many times.
MAX_ENCODING_LEVEL = 10


class Redactor:
    """Knows the names of secrets. Extra names add to the defaults."""

    def __init__(
        self,
        headers: Iterable[str] = (),
        params: Iterable[str] = (),
        meta_keys: Iterable[str] = (),
    ) -> None:
        self._headers = SECRET_HEADERS | _normalize_all(headers)
        self._params = SECRET_PARAMS | _normalize_all(params)
        extra_params = self._params - SECRET_PARAMS
        # Spiders also keep headers and parameters in meta.
        self._meta_keys = (
            SECRET_META_KEYS | self._headers | extra_params | _normalize_all(meta_keys)
        )

    def url(self, url: str) -> str:
        """Remove credentials and the values of secret parameters."""
        return self._clean(url, is_url=True)

    def text(self, text: str) -> str:
        """Do the same for every absolute or relative URL inside a text."""
        return self._clean(text, is_url=False)

    def form(self, form: str) -> str:
        """Clean a form body, which looks like a query without its "?"."""
        return self.url(f"?{form}")[1:]

    def proxy(self, proxy: str) -> str:
        """Clean the address of a proxy, which can lack a scheme."""
        if "://" in proxy or "@" not in proxy:
            return self.url(proxy)
        slashes = "//" if proxy.startswith("//") else ""
        return f"{slashes}{REDACTED_CREDENTIALS}@{proxy.rpartition('@')[2]}"

    def headers(self, headers: Mapping[str, list[str]]) -> dict[str, list[str]]:
        return {
            name: [REDACTED] * len(values)
            if normalize_name(name) in self._headers
            else [self.text(value) for value in values]
            for name, values in headers.items()
        }

    def spider_args(self, arguments: Mapping[str, str]) -> dict[str, str]:
        return {
            name: REDACTED if normalize_name(name) in self._params else self.text(value)
            for name, value in arguments.items()
        }

    def secret_keys(self, extra: Iterable[str] = ()) -> frozenset[str]:
        """The normalized names of secret values in meta and cb_kwargs."""
        return self._meta_keys | _normalize_all(extra)

    def _clean(self, text: str, is_url: bool) -> str:
        highest_level = _encoding_level(text)
        if highest_level > MAX_ENCODING_LEVEL:
            return REDACTED
        # A text that starts like a URL can have a secret with a space or quote.
        is_mostly_url = is_url or _START_OF_URL.match(text) is not None
        for level in range(highest_level + 1):
            text = _credentials(level, is_url).sub(
                rf"\g<start>{REDACTED_CREDENTIALS}\g<at>", text
            )
            text = self._clean_parameters(text, *_parameters(level, is_mostly_url))
        return text

    def _clean_parameters(
        self, text: str, start: re.Pattern[str], end: re.Pattern[str]
    ) -> str:
        parts: list[str] = []
        copied = 0
        match = start.search(text)
        while match:
            value_start = value_end = match.end()
            if normalize_name(match["name"]) in self._params:
                found = end.search(text, value_start)
                value_end = found.start() if found else len(text)
            if value_end > value_start:
                parts += [text[copied:value_start], REDACTED]
                copied = value_end
            # Values of other parameters are searched too. They can hold a URL.
            match = start.search(text, value_end)
        return "".join([*parts, text[copied:]])


def normalize_name(name: Any) -> str:
    """Reduce the spellings of a name to one: ``X-Token``, ``user[x_token]``..."""
    if isinstance(name, bytes):
        name = name.decode("latin-1")
    if not isinstance(name, str):
        return ""
    for _ in range(3):
        name = unquote(name)
    innermost = [part for part in re.split(r"[\[\]]", name) if part.strip()]
    return innermost[-1].strip().lower().replace("-", "_") if innermost else ""


def _normalize_all(names: Iterable[str]) -> frozenset[str]:
    return frozenset(map(normalize_name, names))


# The patterns below find the parts of a URL without decoding it, so that
# everything else in the text stays exactly as it was.
#
# At level 0 a "?" is written as it is. In a URL that is a parameter of another
# URL, at level 1, it is "%3F", and one level deeper it is "%253F". The value of
# a parameter ends at an "&" of its own level or of a lower one. An "&" of a
# higher level is a character of the value itself.

_START_OF_URL = re.compile(r"\s*(?:[a-z][a-z0-9+.\-]{0,20}:(?:\\*/){2}|[?/&#])", re.I)

_ENCODED_PERCENT = re.compile(r"%((?:25)*)")


def _encoding_level(text: str) -> int:
    if "%" not in text:
        return 0
    return max(len(match) // 2 + 1 for match in _ENCODED_PERCENT.findall(text))


def _at_level(raw: str, codes: str, level: int) -> str:
    """Match a character at exactly this level. ``codes`` are its hex codes."""
    return f"(?:{raw})" if level == 0 else f"(?:%(?:25){{{level - 1}}}(?:{codes}))"


def _up_to_level(raw: str, codes: str, level: int) -> str:
    if level == 0:
        return f"(?:{raw})"
    return f"(?:{raw}|%(?:25){{0,{level - 1}}}(?:{codes}))"


@cache
def _parameters(level: int, is_url: bool) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """Patterns for "?name=" and for the end of the value."""
    # JSON inside a page often writes "&" as "\u0026".
    separators = r"[?&;#]|\\+u00(?:3f|26|3b|23)"
    separator_codes = "3F|26|3B|23"
    equals = r"(?:=|%(?:25)*3D|\\+u003d)"
    end = _up_to_level(r"[&#]|\\+u00(?:26|23)", "26|23", level)
    not_in_name = f"{_up_to_level(separators, separator_codes, level)}|{equals}"
    if not is_url:
        end = rf"(?:{end}|[\s\"'<>])"
        not_in_name = rf"{not_in_name}|[\s\"'<>]"
    start = (
        f"{_at_level(separators, separator_codes, level)}"
        f"(?P<name>(?:(?!{not_in_name}).){{1,200}}){equals}"
    )
    return re.compile(start, re.I | re.S), re.compile(end, re.I)


@cache
def _credentials(level: int, is_url: bool) -> re.Pattern[str]:
    """A pattern for "://user:password@"."""
    colon = r"(?::|%(?:25)*3A)"
    slashes = _at_level(r"\\*/", "2F", level) + "{2}"
    end = _up_to_level(r"[/?#]", "2F|3F|23", level)
    at = _up_to_level("@", "40", level)
    if is_url:
        credentials = f"(?:(?!{end}).)*"
    else:
        # In a text, "https://a.example,joe@b.example" holds no credentials, and
        # neither does "https://a.example:80,joe@b.example".
        user = rf"(?:(?!{end}|{at}|{colon}|[\s\"'<>|,;]).)*"
        port = r"\d{1,5}(?:[\s\"'<>|,;]|$)"
        password = rf"(?!{port})(?:(?!{end}|[\s\"<>]).)*"
        credentials = f"{user}(?:{colon}{password})?"
    return re.compile(
        f"(?P<start>{colon}{slashes}){credentials}(?P<at>{at})", re.I | re.S
    )
