"""Describes a response for the recording, and builds it again for replay."""

from __future__ import annotations

from typing import Any

from scrapy import Request
from scrapy.exceptions import (
    CannotResolveHostError,
    DecompressionError,
    DownloadCancelledError,
    DownloadConnectionRefusedError,
    DownloadFailedError,
    DownloadTimeoutError,
    IgnoreRequest,
    ResponseDataLossError,
    UnsupportedURLSchemeError,
)
from scrapy.http import (
    Headers,
    HtmlResponse,
    JsonResponse,
    Response,
    TextResponse,
    XmlResponse,
)

from scrapy_blackbox.pages import InlineAnswer, PackedBody, SavedResponse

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


# The errors of a download that Scrapy itself raises, also by name only.
DOWNLOAD_ERRORS: dict[str, type[Exception]] = {
    error.__name__: error
    for error in (
        CannotResolveHostError,
        DecompressionError,
        DownloadCancelledError,
        DownloadConnectionRefusedError,
        DownloadFailedError,
        DownloadTimeoutError,
        IgnoreRequest,
        ResponseDataLossError,
        UnsupportedURLSchemeError,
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


def headers_to_text(headers: Headers) -> dict[str, list[str]]:
    return {
        name.decode("latin-1"): [value.decode("latin-1") for value in values]
        for name, values in headers.items()
    }


def encoding(response: Response) -> str | None:
    return response.encoding if isinstance(response, TextResponse) else None


def build_response(page: SavedResponse, request: Request) -> Response:
    options: dict[str, Any] = {"encoding": page.encoding} if page.encoding else {}
    headers = {
        name: [value.encode("latin-1") for value in values]
        for name, values in page.headers.items()
    }
    return RESPONSE_CLASSES[page.response_class](
        page.url,
        status=page.status,
        headers=headers,
        body=page.body.unpack() if isinstance(page.body, PackedBody) else page.body,
        request=request,
        **options,
    )


def build_error(answer: InlineAnswer) -> Exception:
    """The error that a callback got in place of a response."""
    return DOWNLOAD_ERRORS[answer.error_type or ""](answer.error_text or "")
