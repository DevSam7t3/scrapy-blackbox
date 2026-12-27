"""Describes what a callback receives, before the callback can change it."""

from __future__ import annotations

from dataclasses import dataclass

from scrapy import Request, Spider
from scrapy.http import Response

from scrapy_blackbox.codec import Encoder, JsonObject
from scrapy_blackbox.policy import META_KEY
from scrapy_blackbox.redact import Redactor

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


@dataclass(frozen=True, slots=True)
class CallbackInput:
    url: str
    callback: str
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
        self, response: Response, spider: Spider, secret_keys: tuple[str, ...] = ()
    ) -> CallbackInput:
        """Describe the input. ``secret_keys`` are hidden besides the usual ones.

        Raises ``ValueError`` if a replay could not find the callback again.
        """
        request = response.request
        assert request is not None
        hidden = self._redactor.secret_keys(secret_keys)
        saved_meta = {
            key: value
            for key, value in request.meta.items()
            if key not in INTERNAL_META_KEYS
        }
        meta = self._encoder.fields(saved_meta, hidden)
        cb_kwargs = self._encoder.fields(request.cb_kwargs, hidden)
        url = self._redactor.url(response.url)

        losses = [
            f"meta[{key!r}]: {reason}"
            for key, reason in meta.losses.items()
            if key not in DOWNLOAD_META_KEYS
        ]
        losses += [
            f"cb_kwargs[{key!r}]: {reason}" for key, reason in cb_kwargs.losses.items()
        ]
        if url != response.url:
            losses.append("url: redacted")
        if request.method != "GET" or request.body:
            losses.append("request method and body: not saved")
        return CallbackInput(
            url, _callback_name(request, spider), cb_kwargs.data, meta.data, losses
        )


def _callback_name(request: Request, spider: Spider) -> str:
    """The name that replay can use to find the callback again."""
    if request.callback is None:
        # Scrapy calls this method, which calls parse() unless a class such as
        # CrawlSpider overrides it.
        return "_parse"
    name: str = getattr(request.callback, "__name__", "")
    if getattr(spider, name, None) != request.callback:
        raise ValueError("the callback is not a method of the spider")
    return name
