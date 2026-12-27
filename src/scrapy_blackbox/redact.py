"""Removes secrets before anything is saved."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from urllib.parse import quote, unquote

REDACTED = "[redacted]"

SECRET_HEADERS = frozenset(
    {"authorization", "cookie", "proxy-authorization", "set-cookie", "x-api-key"}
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
SECRET_META_KEYS = (SECRET_PARAMS - {"key"}) | {
    "authorization",
    "cookie",
    "cookies",
    "http_pass",
    "http_user",
}

# How many levels of URLs inside the parameters of other URLs are checked.
MAX_NESTED_URLS = 5


class _Patterns:
    """Finds credentials and parameters, up to a character that ends a URL."""

    def __init__(self, end_of_url: str) -> None:
        self.credentials = re.compile(rf"://[^/?#{end_of_url}]*@")
        self.parameter = re.compile(
            rf"(?P<separator>[?&;#])(?P<name>[^=?&;#{end_of_url}]{{1,200}})="
            rf"(?P<value>[^&#{end_of_url}]*)"
        )


# A string that is a URL ends where the string ends. In other text, a URL also
# ends at a space, a quote or an angle bracket.
_WHOLE_URL = _Patterns("")
_IN_TEXT = _Patterns(r"\s\"'<>")


class Redactor:
    """Knows the names of secrets. Extra names add to the defaults."""

    def __init__(
        self,
        headers: Iterable[str] = (),
        params: Iterable[str] = (),
        meta_keys: Iterable[str] = (),
    ) -> None:
        self._headers = SECRET_HEADERS | _lowercase(headers)
        self._params = SECRET_PARAMS | _lowercase(params)
        self._meta_keys = SECRET_META_KEYS | _lowercase(meta_keys)

    def url(self, url: str) -> str:
        """Remove credentials and the values of secret parameters."""
        return self._clean(url, _WHOLE_URL)

    def text(self, text: str) -> str:
        """Do the same for every absolute or relative URL inside a text."""
        return self._clean(text, _IN_TEXT)

    def form(self, form: str) -> str:
        """Clean a form body, which looks like a query without its "?"."""
        return self.url(f"?{form}")[1:]

    def headers(self, headers: Mapping[str, list[str]]) -> dict[str, list[str]]:
        return {
            name: [REDACTED] * len(values)
            if name.lower() in self._headers
            else [self.text(value) for value in values]
            for name, values in headers.items()
        }

    def spider_args(self, arguments: Mapping[str, str]) -> dict[str, str]:
        return {
            name: REDACTED if name.lower() in self._params else self.text(value)
            for name, value in arguments.items()
        }

    def meta_keys(self, extra: Iterable[str] = ()) -> frozenset[str]:
        """The keys of meta and cb_kwargs, in lower case, whose values are secret."""
        return self._meta_keys | _lowercase(extra)

    def _clean(self, text: str, patterns: _Patterns, depth: int = 0) -> str:
        def clean_parameter(match: re.Match[str]) -> str:
            separator, name, value = match.group("separator", "name", "value")
            if unquote(name).strip().lower() in self._params:
                value = REDACTED if value else value
            elif depth < MAX_NESTED_URLS:
                value = self._clean_value(value, patterns, depth + 1)
            elif "=" in unquote(value) or "%" in unquote(value):
                # Too deep to check, so assume the worst.
                value = REDACTED
            return f"{separator}{name}={value}"

        if "://" in text:
            text = patterns.credentials.sub("://", text)
        return patterns.parameter.sub(clean_parameter, text)

    def _clean_value(self, value: str, patterns: _Patterns, depth: int) -> str:
        """Clean a parameter value, which can itself be a URL.

        Requests that go through a gateway carry the real URL this way.
        """
        value = self._clean(value, patterns, depth)
        decoded = unquote(value)
        if decoded == value:
            return value
        cleaned = self._clean(decoded, _WHOLE_URL, depth)
        # Keep the original spelling when there was nothing to remove.
        return value if cleaned == decoded else quote(cleaned, safe="")


def _lowercase(names: Iterable[str]) -> frozenset[str]:
    return frozenset(name.lower() for name in names)
