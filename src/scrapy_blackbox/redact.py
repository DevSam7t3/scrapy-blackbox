"""Removes secrets before anything is saved.

A secret is recognised by its name, such as the parameter ``token`` or the header
``Cookie``. Names are compared without case, and ``-`` equals ``_``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from functools import cache, lru_cache
from typing import Any
from urllib.parse import unquote

REDACTED = "[redacted]"

# Brackets are not allowed in this part of a URL.
REDACTED_CREDENTIALS = "redacted"

# Stands for every name that ends with a secret word, such as "session_token" or
# "dbPassword". URLs do not use it, because sites have many harmless names there.
ENDS_WITH_SECRET_WORD = "*secret"

SECRET_LAST_WORDS = frozenset({"passwd", "password", "pwd", "secret", "token"})

# A token that only names the next page is not a secret.
PAGING_WORDS = frozenset({"continuation", "cursor", "next", "page"})

SECRET_HEADERS = frozenset(
    {
        ENDS_WITH_SECRET_WORD,
        "authorization",
        "cookie",
        "proxy_authorization",
        "set_cookie",
        "x_api_key",
    }
)

SECRET_PARAMS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth_token",
        "client_secret",
        "id_token",
        "key",
        "password",
        "refresh_token",
        "secret",
        "session_token",
        "signature",
        "token",
    }
)

# "key" is left out, because spiders often use it for harmless values.
SECRET_META_KEYS = (SECRET_PARAMS - {"key"}) | {"cookies", "http_pass", "http_user"}

# Words that make the name of a spider argument secret.
SECRET_WORDS = frozenset(
    {
        "auth",
        "credentials",
        "key",
        "pass",
        "passwd",
        "password",
        "pwd",
        "secret",
        "session",
        "token",
    }
)

# A URL inside a parameter of another URL is percent-encoded once more. Nothing
# ordinary is encoded this many times.
MAX_ENCODING_LEVEL = 10

MAX_NAME_LENGTH = 200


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
            if is_secret_name(name, self._headers)
            else [self.text(value) for value in values]
            for name, values in headers.items()
        }

    def spider_args(self, arguments: Mapping[str, str]) -> dict[str, str]:
        return {
            name: REDACTED if self._is_secret_argument(name) else self.text(value)
            for name, value in arguments.items()
        }

    def _is_secret_argument(self, name: str) -> bool:
        # Arguments are for one spider, so any secret word is reason enough.
        is_secret = not SECRET_WORDS.isdisjoint(_words_of_name(name))
        return is_secret or is_secret_name(name, self._params)

    def secret_keys(self, extra: Iterable[str] = ()) -> frozenset[str]:
        """The normalized names of secret values in meta and cb_kwargs."""
        return self._meta_keys | _normalize_all(extra)

    def _clean(self, text: str, is_url: bool) -> str:
        if not _HINT_OF_SECRET.search(text):
            return text
        highest_level = _encoding_level(text)
        if highest_level > MAX_ENCODING_LEVEL:
            return REDACTED
        # If the whole text is one URL, a quote does not end it.
        is_one_url = is_url or _ONE_URL.fullmatch(text) is not None
        for level in range(highest_level + 1):
            text = _credentials(level, is_url).sub(
                rf"\g<start>{REDACTED_CREDENTIALS}\g<at>", text
            )
            text = self._clean_parameters(text, *_parameters(level, is_one_url))
        return text

    def _clean_parameters(
        self, text: str, start: re.Pattern[str], end: re.Pattern[str]
    ) -> str:
        parts: list[str] = []
        copied = 0
        match = start.search(text)
        while match:
            value_start = value_end = match.end()
            if is_secret_name(match["name"], self._params):
                found = end.search(text, value_start)
                value_end = found.start() if found else len(text)
            if value_end > value_start:
                parts += [text[copied:value_start], REDACTED]
                copied = value_end
            # Values of other parameters are searched too. They can hold a URL.
            match = start.search(text, value_end)
        return "".join([*parts, text[copied:]])


def is_redacted(text: str) -> bool:
    """Whether a saved text had a secret."""
    return REDACTED in text or f"{REDACTED_CREDENTIALS}@" in text


def is_secret_name(name: Any, secret_names: frozenset[str]) -> bool:
    """Whether a name, or a part of one such as ``user[password]``, is secret."""
    if not secret_names:
        return False
    if isinstance(name, bytes):
        name = name.decode("latin-1")
    if not isinstance(name, str) or len(name) > MAX_NAME_LENGTH:
        return False
    return not secret_names.isdisjoint(_parts_of_name(name))


# The same few names come back for every request and item.
@lru_cache(maxsize=10_000)
def _parts_of_name(name: str) -> frozenset[str]:
    decoded = unquote(name)
    while decoded != name:
        name, decoded = decoded, unquote(decoded)
    parts = {normalize_name(part) for part in re.split(r"[\[\]]", name)}
    if any(map(_ends_with_secret_word, re.split(r"[\[\]]", name))):
        parts.add(ENDS_WITH_SECRET_WORD)
    return frozenset(parts)


def _ends_with_secret_word(name: str) -> bool:
    words = _words_of_name(name)
    return words[-1] in SECRET_LAST_WORDS and PAGING_WORDS.isdisjoint(words)


def _words_of_name(name: str) -> list[str]:
    """Split a name such as "db_password" or "dbPassword"."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return normalize_name(spaced).split("_")


def normalize_name(name: str) -> str:
    """Reduce the spellings of a name to one. In a URL, a "+" means a space."""
    return name.replace("+", " ").strip().lower().replace("-", "_")


def _normalize_all(names: Iterable[str]) -> frozenset[str]:
    return frozenset(map(normalize_name, names))


# The patterns below find the parts of a URL without decoding it, so that
# everything else in the text stays exactly as it was.
#
# At level 0 a "?" is written as it is. In a URL that is a parameter of another
# URL, at level 1, it is "%3F", and one level deeper it is "%253F". The value of
# a parameter ends at an "&" of its own level or of a lower one. An "&" of a
# higher level is a character of the value itself.

_HINT_OF_SECRET = re.compile(r"[?&;#@%]|\\u00")

_ONE_URL = re.compile(r"(?:[a-z][a-z0-9+.\-]{0,20}:(?:\\*/){2}|[?/])\S*", re.I)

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
    separators = r"[?&;#]|\\u00(?:3f|26|3b|23)"
    separator_codes = "3F|26|3B|23"
    equals = r"(?:=|%(?:25)*3D|\\u003d)"
    end = _up_to_level(r"[&#]|\\u00(?:26|23)", "26|23", level)
    not_in_name = f"{_up_to_level(separators, separator_codes, level)}|{equals}"
    if not is_url:
        # An apostrophe can be part of a value. It only ends one if the next
        # character shows that it is a closing quote.
        end = rf"(?:{end}|[\s\"<>]|'(?=[\s\"<>,;)\]}}]|$))"
        not_in_name = rf"{not_in_name}|[\s\"'<>]"
    start = (
        f"{_at_level(separators, separator_codes, level)}"
        f"(?P<name>(?:(?!{not_in_name}).){{1,{MAX_NAME_LENGTH}}}){equals}"
    )
    return re.compile(start, re.I | re.S), re.compile(end, re.I)


@cache
def _credentials(level: int, is_url: bool) -> re.Pattern[str]:
    """A pattern for "://user:password@"."""
    colon = r"(?::|%(?:25)*3A)"
    slashes = _at_level(r"\\*/", "2F", level) + "{2}"
    end = _up_to_level(r"[/?#]", "2F|3F|23", level)
    # Python's quote() keeps "/" but encodes "@", so the levels can differ.
    at = r"(?:@|%(?:25)*40)"
    if is_url:
        credentials = f"(?:(?!{end}).)*"
    else:
        # In a text, "https://a.example,joe@b.example" holds no credentials, and
        # neither does "https://a.example:80,joe@b.example".
        host = r"(?:localhost|[\w\-]+(?:\.[\w\-]+)+)"
        not_a_host = rf"(?!{host}(?:{colon}\d{{1,5}})?(?:[\s\"'<>|,;]|$))"
        user = rf"(?:(?!{end}|{at}|{colon}|[\s\"<>]).)*"
        password = rf"(?:(?!{end}|[\s\"<>]).)*"
        only_user = rf"(?:(?!{end}|{at}|{colon}|[\s\"'<>|,;]).)*"
        credentials = f"{not_a_host}(?:{user}{colon}{password}|{only_user})"
    return re.compile(
        f"(?P<start>{colon}{slashes}){credentials}(?P<at>{at})", re.I | re.S
    )
