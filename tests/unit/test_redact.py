from __future__ import annotations

import time
from urllib.parse import quote

import pytest

from scrapy_blackbox.redact import SECRET_PARAMS, Redactor

SECRET = "s3cr3t"
redactor = Redactor()


@pytest.mark.parametrize("name", sorted(SECRET_PARAMS))
@pytest.mark.parametrize("place", ["?a=1&{}={}", "?{}={}&a=1", "#{}={}", "?a=1;{}={}"])
def test_every_secret_parameter_is_removed_from_a_url(name: str, place: str) -> None:
    url = "https://shop.example/p" + place.format(name.upper(), SECRET)

    cleaned = redactor.url(url)

    assert SECRET not in cleaned
    assert cleaned == url.replace(SECRET, "[redacted]")


@pytest.mark.parametrize(
    "url",
    [
        "https://shop.example/p?page=2&monkey=1&tokens=5#top",
        "https://shop.example/a%20b?q=%C3%BC&empty=&flag",
        "https://shop.example/?next=https%3A%2F%2Fshop.example%2F%3Fpage%3D2",
        "https://shop.example/@user",
        "http://[::1]:80/",
        "not a url",
        "",
    ],
)
def test_a_url_without_secrets_does_not_change(url: str) -> None:
    assert redactor.url(url) == url
    assert redactor.text(url) == url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"http://user:{SECRET}@proxy.example:80", "http://proxy.example:80"),
        (f"socks5://user:{SECRET}@proxy.example", "socks5://proxy.example"),
        (f"http://user:{SECRET}@{SECRET}@proxy.example", "http://proxy.example"),
        (
            f"http://a.example/?api%5Fkey={SECRET}",
            "http://a.example/?api%5Fkey=[redacted]",
        ),
        (
            f"http://a.example/?token={SECRET}'{SECRET} {SECRET}",
            "http://a.example/?token=[redacted]",
        ),
        (f"/relative?token={SECRET}", "/relative?token=[redacted]"),
    ],
)
def test_credentials_and_unusual_urls(url: str, expected: str) -> None:
    assert redactor.url(url) == expected


@pytest.mark.parametrize("depth", range(8))
def test_a_url_inside_a_gateway_url_is_cleaned(depth: int) -> None:
    url = f"https://shop.example/p?id=7&token={SECRET}"
    for _ in range(depth):
        url = f"https://gateway.example/?render=1&url={quote(url, safe='')}"

    assert SECRET not in redactor.url(url)


def test_an_unencoded_url_inside_a_url_is_cleaned() -> None:
    url = f"https://gateway.example/?url=https://shop.example/?token={SECRET}"

    assert SECRET not in redactor.url(url)


def test_urls_inside_a_text_are_cleaned() -> None:
    text = (
        f'Failed <a href="https://u:{SECRET}@a.example/?key={SECRET}&amp;b=1">, '
        f"then '/next?b=1&amp;token={SECRET}' at 10:30"
    )

    assert redactor.text(text) == (
        'Failed <a href="https://a.example/?key=[redacted]&amp;b=1">, '
        "then '/next?b=1&amp;token=[redacted]' at 10:30"
    )


def test_forms_headers_and_spider_arguments() -> None:
    assert redactor.form(f"user=me&password={SECRET}") == "user=me&password=[redacted]"
    assert redactor.headers(
        {
            "Set-Cookie": [SECRET, SECRET],
            "AUTHORIZATION": [SECRET],
            "Location": [f"/?token={SECRET}"],
            "Server": ["nginx"],
        }
    ) == {
        "Set-Cookie": ["[redacted]", "[redacted]"],
        "AUTHORIZATION": ["[redacted]"],
        "Location": ["/?token=[redacted]"],
        "Server": ["nginx"],
    }
    assert redactor.spider_args({"token": SECRET, "category": "relays"}) == {
        "token": "[redacted]",
        "category": "relays",
    }


def test_extra_names_add_to_the_defaults() -> None:
    custom = Redactor(headers=["X-Sid"], params=["SID"], meta_keys=["Login"])

    assert custom.url(f"/?sid={SECRET}&token={SECRET}") == (
        "/?sid=[redacted]&token=[redacted]"
    )
    assert custom.headers({"x-sid": [SECRET], "Cookie": [SECRET]}) == {
        "x-sid": ["[redacted]"],
        "Cookie": ["[redacted]"],
    }
    assert {"login", "extra", "token"} <= custom.meta_keys(["Extra"])


@pytest.mark.parametrize(
    "text",
    [
        "a" * 200_000,
        "://" * 70_000,
        "?a=" * 70_000,
        "&" * 200_000,
        "?a=" + "%25" * 70_000,
        "x://" + "u" * 200_000,
    ],
    ids=lambda text: text[:6],
)
def test_long_texts_are_cleaned_quickly(text: str) -> None:
    started_at = time.perf_counter()
    redactor.text(text)
    redactor.url(text)

    assert time.perf_counter() - started_at < 2
