from __future__ import annotations

import time
from urllib.parse import quote, unquote

import pytest

from scrapy_blackbox.redact import SECRET_PARAMS, Redactor, is_secret_name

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
        (f"http://user:{SECRET}@proxy.example:80", "http://redacted@proxy.example:80"),
        (f"socks5://user:{SECRET}@proxy.example", "socks5://redacted@proxy.example"),
        (f"http://u:{SECRET}@{SECRET}@a.example", "http://redacted@a.example"),
        (f"https://u:pa'{SECRET}@a.example/", "https://redacted@a.example/"),
        (f"https://{SECRET}@a.example/", "https://redacted@a.example/"),
        (
            f"http://a.example/?api%5Fkey={SECRET}",
            "http://a.example/?api%5Fkey=[redacted]",
        ),
        (
            f"http://a.example/?token={SECRET}'{SECRET}",
            "http://a.example/?token=[redacted]",
        ),
        (f"/relative?token={SECRET}", "/relative?token=[redacted]"),
        (
            f"/?user[password]={SECRET}&token[]={SECRET}",
            "/?user[password]=[redacted]&token[]=[redacted]",
        ),
        (f"/?user%5Bpassword%5D={SECRET}", "/?user%5Bpassword%5D=[redacted]"),
        (f"/?api-key={SECRET}", "/?api-key=[redacted]"),
        (f"/?token[0]={SECRET}", "/?token[0]=[redacted]"),
        (f"/?a=1&+token={SECRET}", "/?a=1&+token=[redacted]"),
        (f"/?to%252525256ben={SECRET}", "/?to%252525256ben=[redacted]"),
        (f"http://c,country=us:{SECRET}@a.example/", "http://redacted@a.example/"),
        (f"http://u;session=1:{SECRET}@a.example/", "http://redacted@a.example/"),
        (f"http://o'neil:{SECRET}@a.example/", "http://redacted@a.example/"),
        (f"http://u:12,{SECRET}@a.example/", "http://redacted@a.example/"),
        (f"/?token=a%26{SECRET}&b=1", "/?token=[redacted]&b=1"),
    ],
)
def test_credentials_and_unusual_urls(url: str, expected: str) -> None:
    assert redactor.url(url) == expected
    assert redactor.text(url) == expected


@pytest.mark.parametrize("safe", ["/", ":/"])
def test_a_url_that_is_only_partly_encoded_is_cleaned(safe: str) -> None:
    target = f"https://user:{SECRET}@shop.example/p?token={SECRET}"
    url = "https://gateway.example/?url=" + quote(target, safe=safe)

    assert SECRET not in redactor.url(url)
    assert SECRET not in redactor.text(url)


@pytest.mark.parametrize("depth", range(9))
@pytest.mark.parametrize("gateway", ["?render=1&url={}&end=1", "fetch/{}?end=1"])
@pytest.mark.parametrize(
    "target",
    [
        f"https://shop.example/p?q=a+b&token={SECRET}&bytes=%FF",
        f"https://user:{SECRET}@shop.example/p",
    ],
)
def test_a_url_inside_a_gateway_url_is_cleaned(
    target: str, gateway: str, depth: int
) -> None:
    def wrap(url: str) -> str:
        for _ in range(depth):
            url = "https://gateway.example/" + gateway.format(quote(url, safe=""))
        return url

    cleaned = redactor.url(wrap(target))

    assert SECRET not in cleaned
    # Everything else, such as the plus sign and the odd byte, stays the same.
    for _ in range(depth):
        cleaned = unquote(cleaned, errors="surrogateescape")
        cleaned = cleaned.partition("gateway.example/")[2]
        cleaned = cleaned.removeprefix("fetch/").removeprefix("?render=1&url=")
    assert "q=a+b" in cleaned or "redacted@shop.example/p" in cleaned


def test_a_url_that_is_encoded_too_often_is_removed() -> None:
    assert redactor.text("%" + "25" * 12 + "3Ftoken=") == "[redacted]"


@pytest.mark.parametrize(
    "text",
    [
        f"https%3A%2F%2Fa.example%2F%3Ftoken%3D{SECRET}",
        f"https://gateway.example/?url=https://shop.example/?token={SECRET}",
        f"/?a=1\\u0026token={SECRET}",
        f"https:\\/\\/u:{SECRET}@a.example\\/",
    ],
)
def test_a_url_in_another_form_is_cleaned(text: str) -> None:
    assert SECRET not in redactor.text(text)


@pytest.mark.parametrize(
    "text",
    [
        "https://a.example|joe@b.example",
        "https://a.example,joe@b.example",
        "https://a.example:80,joe@b.example",
        "Shop https://a.example;mail:joe@b.example",
        "['https://a.example:80','joe@b.example']",
        "See https://a.example: joe@b.example",
        "https://a.example/@joe",
        "50% off; code=A1 & more = better?",
        "key=value",
        "https://a.example;mail:joe@b.example",
        "'https://a.example','joe@b.example'",
    ],
)
def test_ordinary_text_does_not_change(text: str) -> None:
    assert redactor.text(text) == text


def test_urls_inside_a_text_are_cleaned() -> None:
    text = (
        f'Failed <a href="https://u:{SECRET}@a.example/?key={SECRET}&amp;b=1">, '
        f"then '/next?b=1&amp;token={SECRET}' at 10:30"
    )

    assert redactor.text(text) == (
        'Failed <a href="https://redacted@a.example/?key=[redacted]&amp;b=1">, '
        "then '/next?b=1&amp;token=[redacted]' at 10:30"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "https://a.example/?key=1\nprice 5",
            "https://a.example/?key=[redacted]\nprice 5",
        ),
        ("<a href='/p?key=''it's5'>Buy</a>", "<a href='/p?key=[redacted]'>Buy</a>"),
        ("['/p?key=5','/q']", "['/p?key=[redacted]','/q']"),
        ("# Title\nSee /p?key=5 for more", "# Title\nSee /p?key=[redacted] for more"),
        ("&copy; Shop; key=1; more", "&copy; Shop; key=1; more"),
    ],
)
def test_text_after_a_secret_is_kept(text: str, expected: str) -> None:
    assert redactor.text(text) == expected


@pytest.mark.parametrize(
    "proxy", ["u:{}@a.example:80", "//u:{}@a.example:80", "http://u:{}@a.example:80"]
)
def test_the_password_of_a_proxy_is_removed(proxy: str) -> None:
    cleaned = redactor.proxy(proxy.format(SECRET))

    assert SECRET not in cleaned
    assert cleaned.endswith("redacted@a.example:80")


@pytest.mark.parametrize("proxy", ["a.example:80", "http://a.example:80", ""])
def test_a_proxy_without_a_password_does_not_change(proxy: str) -> None:
    assert redactor.proxy(proxy) == proxy


@pytest.mark.parametrize(
    "name",
    [
        "Authorization",
        "Cookie",
        "Proxy-Authorization",
        "Set-Cookie",
        "X-Api-Key",
        "cookies",
        "http_pass",
        "http_user",
        "password",
        "token",
    ],
)
def test_secret_names_in_meta(name: str) -> None:
    assert is_secret_name(name, redactor.secret_keys())
    assert is_secret_name(name.encode(), redactor.secret_keys())


@pytest.mark.parametrize(
    "name", ["session_token", "X-Auth-Token", "dbPassword", "client[app_secret]"]
)
def test_names_that_end_with_a_secret_word(name: str) -> None:
    assert is_secret_name(name, redactor.secret_keys())
    assert redactor.headers({name: [SECRET]}) == {name: ["[redacted]"]}


@pytest.mark.parametrize(
    "name", ["next_page_token", "tokens", "token_count", "password_field", "secretary"]
)
def test_similar_names_that_are_not_secret(name: str) -> None:
    assert not is_secret_name(name, redactor.secret_keys())


def test_only_known_names_are_secret_in_a_url() -> None:
    url = f"/?session_token={SECRET}&csrf_token=5"

    assert redactor.url(url) == "/?session_token=[redacted]&csrf_token=5"


def test_harmless_names_in_meta() -> None:
    assert not is_secret_name("key", redactor.secret_keys())
    assert not is_secret_name(5, redactor.secret_keys())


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


@pytest.mark.parametrize(
    "name",
    [
        "db_password",
        "dbPassword",
        "auth-token",
        "AWS_SECRET_ACCESS_KEY",
        "privateKey",
        "session",
    ],
)
def test_long_names_of_secret_spider_arguments(name: str) -> None:
    assert redactor.spider_args({name: SECRET}) == {name: "[redacted]"}


def test_harmless_spider_arguments() -> None:
    arguments = {"author": "Joe", "secretary": "Ann", "tokens": "5"}

    assert redactor.spider_args(arguments) == arguments


def test_extra_names_add_to_the_defaults() -> None:
    custom = Redactor(headers=["X-Sid"], params=["SID"], meta_keys=["Login"])

    assert custom.url(f"/?sid={SECRET}&token={SECRET}") == (
        "/?sid=[redacted]&token=[redacted]"
    )
    assert custom.headers({"x-sid": [SECRET], "Cookie": [SECRET]}) == {
        "x-sid": ["[redacted]"],
        "Cookie": ["[redacted]"],
    }
    assert {"login", "extra", "token", "sid", "x_sid"} <= custom.secret_keys(["Extra"])


@pytest.mark.parametrize(
    "text",
    [
        "a" * 200_000,
        "://" * 70_000,
        "?a=" * 70_000,
        "&" * 200_000,
        "?a=" + "%25" * 70_000,
        "x://" + "u" * 200_000,
        "x://" + "a." * 100_000,
        "?" + "\\" * 200_000,
        "?:" + "\\" * 200_000,
        "\\u0026" * 40_000,
    ],
    ids=lambda text: ascii(text[:6]),
)
def test_long_texts_are_cleaned_quickly(text: str) -> None:
    started_at = time.perf_counter()
    redactor.text(text)
    redactor.url(text)

    assert time.perf_counter() - started_at < 2
