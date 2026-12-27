"""Describes a response for the recording, and builds it again for replay."""

from __future__ import annotations

from typing import Any

from scrapy import Request
from scrapy.http import (
    HtmlResponse,
    JsonResponse,
    Response,
    TextResponse,
    XmlResponse,
)

from scrapy_blackbox.pages import RecordedPage

# A recording names one of these classes. It never names an import path, because
# a file from someone else must not choose which code is loaded.
RESPONSE_CLASSES: dict[str, type[Response]] = {
    response_class.__name__: response_class
    for response_class in (
        HtmlResponse,
        XmlResponse,
        JsonResponse,
        TextResponse,
        Response,
    )
}


def response_class_name(response: Response) -> str:
    """The most specific class above that the response belongs to."""
    return next(
        ancestor.__name__
        for ancestor in type(response).__mro__
        if ancestor in RESPONSE_CLASSES.values()
    )


def content_type(response: Response) -> str:
    return (response.headers.get("Content-Type") or b"").decode("latin-1")


def encoding(response: Response) -> str | None:
    return response.encoding if isinstance(response, TextResponse) else None


def build_response(page: RecordedPage, request: Request) -> Response:
    options: dict[str, Any] = {"encoding": page.encoding} if page.encoding else {}
    if page.content_type:
        options["headers"] = {"Content-Type": page.content_type.encode("latin-1")}
    return RESPONSE_CLASSES[page.response_class](
        page.url, status=page.status, body=page.body, request=request, **options
    )
