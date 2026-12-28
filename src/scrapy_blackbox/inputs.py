"""Describes what a callback receives, before the callback can change it."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from scrapy import Request, Spider
from scrapy.http import Response
from scrapy.spiders import CrawlSpider

from scrapy_blackbox.codec import EncodedFields, Encoder, JsonObject
from scrapy_blackbox.policy import META_KEY
from scrapy_blackbox.redact import Redactor
from scrapy_blackbox.responses import headers_to_text

# Scrapy's own bookkeeping, which would confuse a later crawl. Not saved.
INTERNAL_META_KEYS = frozenset(
    {
        "_auth_origin",
        "_auth_proxy",
        "_delay_deadline",
        "_dont_cache",
        "_download_slot_stamp",
        "_httpcache_downloading",
        "_scheme_proxy",
        "body_file",
        "cached_response",
    }
)

# Keys that only affect the download, so a callback has no reason to read them.
# Losing part of their value does not make a replay uncertain.
DOWNLOAD_META_KEYS = frozenset(
    {
        "allow_offsite",
        "autothrottle_dont_adjust_delay",
        "bindaddress",
        META_KEY,
        "delay",
        "delayed",
        "depth",
        "dont_cache",
        "dont_merge_cookies",
        "dont_obey_robotstxt",
        "dont_redirect",
        "dont_retry",
        "download_handler",
        "download_latency",
        "download_maxsize",
        "download_slot",
        "download_timeout",
        "download_warnsize",
        "handle_httpstatus_all",
        "handle_httpstatus_list",
        "http_auth_domain",
        "http_pass",
        "http_user",
        "is_start_request",
        "max_retry_times",
        "priority_adjust",
        "proxy",
        "redirect_times",
        "redirect_ttl",
        "referrer_policy",
        "retry_times",
        "skip_dupefilter_once",
        "verbatim_url",
    }
)


BODY_LOSS = "request body: not saved"
# The second one is in recordings that were made by 0.1.0a2 or earlier.
BODY_LOSSES = frozenset({BODY_LOSS, "request method and body: not saved"})


def loss_of_argument(name: str, reason: str) -> str:
    return f"cb_kwargs[{name!r}]: {reason}"


@dataclass(frozen=True, slots=True)
class CallbackInput:
    callback: str
    # Why a replay cannot call the callback again, if that is so.
    replay_problem: str | None
    cb_kwargs: JsonObject
    meta: JsonObject
    # What a replay cannot restore exactly, and why.
    losses: list[str]


class InputReader:
    """Encodes the inputs of callbacks, without their secrets."""

    def __init__(self, redactor: Redactor) -> None:
        self._redactor = redactor
        self._encoder = Encoder(redactor)

    def read(
        self,
        response: Response,
        spider: Spider,
        own_kwargs: frozenset[str],
        secret_keys: tuple[str, ...] = (),
    ) -> CallbackInput:
        """Describe the input. ``secret_keys`` are hidden besides the usual ones.

        ``own_kwargs`` are the arguments that the spider passed itself.
        """
        request = response.request
        assert request is not None
        made_by_others = {
            name
            for name, value in request.cb_kwargs.items()
            if name not in own_kwargs and type(value).__module__ != "builtins"
        }
        meta, cb_kwargs = self._encode(request, secret_keys, made_by_others)
        losses = [
            f"meta[{key!r}]: {reason}"
            for key, reason in meta.losses.items()
            if key not in DOWNLOAD_META_KEYS
        ]
        losses += [
            loss_of_argument(key, reason) for key, reason in cb_kwargs.losses.items()
        ]
        losses += [
            loss_of_argument(name, "made by a middleware")
            for name in sorted(made_by_others)
        ]
        if self._redactor.url(response.url) != response.url:
            losses.append("url: redacted")
        if request.body:
            losses.append(BODY_LOSS)
        callback = callback_name(request.callback)
        problem = None
        if getattr(spider, callback, None) != (request.callback or spider._parse):
            problem = "the callback is not a method of the spider"
        return CallbackInput(callback, problem, cb_kwargs.data, meta.data, losses)

    def describe(self, request: Request, secret_keys: tuple[str, ...]) -> JsonObject:
        """The columns that describe a request which never got a response."""
        meta, cb_kwargs = self._encode(request, secret_keys)
        headers = self._redactor.headers(headers_to_text(request.headers))
        return {
            "meta_json": json.dumps(meta.data),
            "cb_kwargs_json": json.dumps(cb_kwargs.data),
            "headers_json": json.dumps(headers),
        }

    def _encode(
        self,
        request: Request,
        secret_keys: tuple[str, ...],
        made_by_others: Collection[str] = (),
    ) -> tuple[EncodedFields, EncodedFields]:
        """Encode meta and cb_kwargs.

        Objects such as the page objects of scrapy-poet are left out, because a
        replay has to make them again with the current code.
        """
        hidden = self._redactor.secret_keys(secret_keys)
        meta = {
            key: value
            for key, value in request.meta.items()
            if key not in INTERNAL_META_KEYS
        }
        cb_kwargs = {
            name: value
            for name, value in request.cb_kwargs.items()
            if name not in made_by_others
        }
        return (
            self._encoder.fields(meta, hidden),
            self._encoder.fields(cb_kwargs, hidden),
        )


# Scrapy calls this method if a request has no callback. It calls parse(), unless
# a class such as CrawlSpider overrides it.
DEFAULT_CALLBACK = "_parse"

# The one that a CrawlSpider uses for all of its rules.
CALLBACK_OF_RULES = "_callback"


def callback_name(callback: Callable[..., Any] | None) -> str:
    if callback is None:
        return DEFAULT_CALLBACK
    return str(getattr(callback, "__name__", type(callback).__name__))


def name_of_callback(request: Request, spider: Spider) -> str:
    """The function of the spider that will parse the response."""
    rule: Any = request.meta.get("rule")
    if isinstance(spider, CrawlSpider) and request.callback == spider._callback:
        # Scrapy uses one callback for all rules, and calls theirs from it.
        with suppress(IndexError, TypeError):
            own: Any = spider._rules[rule].callback
            return callback_name(own) if own else CALLBACK_OF_RULES
    return callback_name(request.callback)


def callback_text(name: str) -> str:
    """Scrapy calls ``_parse`` if a request has no callback. Spiders have parse."""
    return "parse" if name == "_parse" else name
