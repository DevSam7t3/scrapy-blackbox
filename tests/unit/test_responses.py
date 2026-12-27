from __future__ import annotations

import pytest
from scrapy import Request
from scrapy.http import HtmlResponse, JsonResponse, Response, XmlResponse

from scrapy_blackbox.pages import RecordedPage
from scrapy_blackbox.responses import (
    build_response,
    content_type,
    encoding,
    response_class_name,
)

URL = "http://shop.example/data.json"


class CustomHtmlResponse(HtmlResponse):
    pass


@pytest.mark.parametrize(
    ("response", "expected_class"),
    [
        # The URL and the missing Content-Type both suggest another class.
        (HtmlResponse(URL, body="<b>ü</b>", encoding="cp1252"), HtmlResponse),
        (CustomHtmlResponse(URL, body=b"<b></b>"), HtmlResponse),
        (XmlResponse(URL, body=b"<a/>", headers={"Content-Type": "x/y"}), XmlResponse),
        (JsonResponse(URL, body=b"{}"), JsonResponse),
        (Response(URL, body=b"\x00\xff", status=206), Response),
    ],
)
def test_a_rebuilt_response_matches_the_original(
    response: Response, expected_class: type[Response]
) -> None:
    page = RecordedPage(
        url=response.url,
        status=response.status,
        response_class=response_class_name(response),
        content_type=content_type(response),
        encoding=encoding(response),
        body=response.body,
        callback="parse",
        cb_kwargs={},
        items=[],
        meta={},
        losses=[],
    )

    rebuilt = build_response(page, Request(URL))

    assert type(rebuilt) is expected_class
    assert (rebuilt.url, rebuilt.status, rebuilt.body) == (
        response.url,
        response.status,
        response.body,
    )
    assert content_type(rebuilt) == content_type(response)
    assert encoding(rebuilt) == encoding(response)
