"""What a replay cannot know, cannot do, and must not leave behind."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

import pytest
from scrapy import Request
from scrapy.exceptions import IgnoreRequest
from scrapy.http import HtmlResponse, Response
from scrapy.utils.request import fingerprint
from twisted.internet.error import DNSLookupError

from scrapy_blackbox.replay import PageResult, ReplayOptions, replay
from scrapy_blackbox.replay.compare import Outcome
from scrapy_blackbox.replay.network import ConnectionBlockedError, block_connections
from scrapy_blackbox.store.reader import RecordingError
from tests.conftest import Crawl
from tests.crawling import CrawlThread, SiteSpider, offline
from tests.integration.conftest import Record, Replay
from tests.integration.spiders import BrokenProductSpider, ProductSpider
from tests.integration.test_safe_replay import InlineSpider, change, record_with
from tests.recordings import query
from tests.server import Site

# The recorder must not disturb the crawl


class AccountFingerprinter:
    def fingerprint(self, request: Request) -> bytes:
        return fingerprint(request, include_headers=["X-Account"])


class AccountMiddleware:
    def process_request(self, request: Request) -> None:
        if "account" in request.meta:
            request.headers["X-Account"] = request.meta["account"]


def serve_account(request: Request) -> Response:
    account = request.headers.get("X-Account") or b"nobody"
    return HtmlResponse(request.url, body=account, encoding="utf-8", request=request)


class InlineAccounts(SiteSpider):
    async def parse(self, response: Response) -> AsyncIterator[Any]:
        for account in ("alice", "bob"):
            inline: Any = await Request(self.site.url("/me"), meta={"account": account})
            yield {"account": account, "answer": inline.text}


class YieldedAccounts(SiteSpider):
    def parse(self, response: Response) -> Iterator[Any]:
        for account in ("alice", "bob"):
            yield Request(
                self.site.url("/me"),
                self.parse_account,
                meta={"account": account},
                dont_filter=True,
            )

    def parse_account(self, response: Any) -> Iterator[Any]:
        yield {"account": response.meta["account"], "answer": response.text}


@pytest.mark.parametrize("spider", [InlineAccounts, YieldedAccounts])
def test_the_recorder_does_not_fix_a_fingerprint_too_early(
    crawl: Crawl, tmp_path: Path, spider: type[SiteSpider]
) -> None:
    path = record_with(
        crawl,
        spider,
        tmp_path / "recordings",
        CONCURRENT_REQUESTS=1,
        REQUEST_FINGERPRINTER_CLASS=AccountFingerprinter,
        DOWNLOADER_MIDDLEWARES={AccountMiddleware: 100},
        HTTPCACHE_ENABLED=True,
        HTTPCACHE_DIR=str(tmp_path / "cache"),
        **offline(serve_account),
    )
    items = [json.loads(row["data_json"]) for row in query(path, "SELECT * FROM items")]

    assert len(items) == 2
    assert all(item["account"] == item["answer"] for item in items)


# The network block


def test_the_block_ends_with_the_last_replay_that_overlaps(
    record: Record, crawl_thread: CrawlThread, site: Site
) -> None:
    class SlowSpider(ProductSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:  # type: ignore[override]
            await asyncio.sleep(0.1)
            yield {"a": 1}

    path = record(SlowSpider)
    before = (dict(vars(socket.socket)), socket.getaddrinfo)

    async def run_two() -> None:
        async def later() -> None:
            await asyncio.sleep(0.05)
            await replay(SlowSpider, path)

        await asyncio.gather(replay(SlowSpider, path), later())

    crawl_thread.run(run_two())

    assert (dict(vars(socket.socket)), socket.getaddrinfo) == before


def test_a_kept_function_works_after_the_block() -> None:
    attempts: list[str] = []
    original = socket.getaddrinfo

    release = block_connections(attempts.append)
    kept = socket.getaddrinfo
    try:
        socket.getaddrinfo = lambda *args, **kwargs: kept(*args, **kwargs)
        with pytest.raises(ConnectionBlockedError):
            socket.getaddrinfo("127.0.0.1", 80)
        release()
        assert socket.getaddrinfo("127.0.0.1", 80)
    finally:
        socket.getaddrinfo = original

    assert attempts == ["127.0.0.1:80"]


@pytest.mark.parametrize(
    ("connect", "target"),
    [
        (lambda: socket.getnameinfo(("127.0.0.1", 80), 0), "127.0.0.1:80"),
        (lambda: socket.gethostbyname("shop.example"), "shop.example"),
        (lambda: socket.getaddrinfo(host="a.example", port=1), "a.example:1"),
        (lambda: socket.create_connection(("b.example", 2)), "b.example:2"),
        (lambda: socket.socket().connect_ex(("127.0.0.1", 9)), "127.0.0.1:9"),
    ],
)
def test_what_is_blocked_is_named(connect: Callable[[], Any], target: str) -> None:
    attempts: list[str] = []
    release = block_connections(attempts.append)
    try:
        with pytest.raises(ConnectionBlockedError) as error:
            connect()
    finally:
        release()

    assert attempts == [target]
    assert error.value.errno is not None


def test_twisted_cannot_look_up_names(
    record: Record, crawl_thread: CrawlThread, caplog: pytest.LogCaptureFixture
) -> None:
    class TwistedSpider(SiteSpider):
        is_replay: ClassVar[bool] = False

        async def parse(self, response: Response) -> AsyncIterator[Any]:
            from twisted.internet import endpoints, protocol, reactor

            if self.is_replay:
                name = "secret.shop.example"
                point = endpoints.HostnameEndpoint(reactor, name, 80)
                try:
                    factory: Any = protocol.Factory.forProtocol(protocol.Protocol)
                    await point.connect(factory).asFuture(asyncio.get_running_loop())
                except DNSLookupError:
                    yield {"is_blocked": True}

    class Replayed(TwistedSpider):
        is_replay = True

    path = record(TwistedSpider)
    from twisted.internet import reactor

    before = reactor.nameResolver

    (result,) = crawl_thread.run(replay(Replayed, path)).pages

    assert result.items == [{"is_blocked": True}]
    assert "blocked a connection to secret.shop.example" in caplog.text
    assert reactor.nameResolver is before


# A replay always ends


def test_a_cancelled_replay_stays_offline_and_raises(
    record: Record, crawl_thread: CrawlThread
) -> None:
    attempts: list[str] = []

    class PersistentSpider(ProductSpider):
        port: int

        async def parse(self, response: Response) -> AsyncIterator[Any]:  # type: ignore[override]
            for _ in range(8):
                try:
                    socket.create_connection(("127.0.0.1", self.port), 1).close()
                    attempts.append("connected")
                except ConnectionBlockedError:
                    attempts.append("blocked")
                await asyncio.sleep(0.05)
            yield {"a": 1}

    path = record(ProductSpider)

    async def run() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                replay(
                    PersistentSpider,
                    path,
                    None,
                    ReplayOptions(spider_args={"port": 9}),
                ),
                0.15,
            )

    crawl_thread.run(run())

    assert set(attempts) == {"blocked"}


def test_a_callback_that_waits_for_ever_is_given_up(
    record: Record, crawl_thread: CrawlThread, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("scrapy_blackbox.replay.runner.STOP_SECONDS", 0.1)
    events: list[asyncio.Event] = []

    class WaitingSpider(ProductSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:  # type: ignore[override]
            events.append(asyncio.Event())
            await events[0].wait()
            yield {"a": 1}

    path = record(ProductSpider)

    async def run() -> tuple[list[PageResult], bool]:
        options = ReplayOptions(patience=0.2)
        results = (await replay(WaitingSpider, path, None, options)).pages
        try:
            socket.getaddrinfo("127.0.0.1", 1)
            is_blocked = False
        except ConnectionBlockedError:
            is_blocked = True
        # Lets the callback end, and the block with it.
        events[0].set()
        await asyncio.sleep(0.3)
        return results, is_blocked

    (result,), is_blocked = crawl_thread.run(run())

    assert result.outcome is Outcome.CANNOT_REPLAY
    assert "no progress for 0.2 seconds" in str(result.error)
    assert is_blocked
    assert socket.getaddrinfo("127.0.0.1", 1)


# Values that are not saved


def read_agent(response: Any) -> Any:
    return "User-Agent" in response.request.headers


def read_ip(response: Any) -> Any:
    return str(response.ip_address)


def read_own_attribute(response: Any) -> Any:
    return response.api_data


def read_all_headers(response: Any) -> Any:
    return len(response.request.headers.items())


def copy_headers(response: Any) -> Any:
    return str(dict(response.headers)[b"Set-Cookie"])


def read_cookies(response: Any) -> Any:
    return str(response.request.cookies)


@pytest.mark.parametrize(
    ("read", "doubt"),
    [
        (read_agent, "it read response.request.headers['User-Agent']"),
        (read_ip, "it read response.ip_address"),
        (read_own_attribute, "it read response.api_data"),
        (read_all_headers, "it read response.request.headers,"),
        (read_cookies, "it read response.request.cookies"),
        (copy_headers, "a value that was removed"),
    ],
)
def test_reading_an_unsaved_value_makes_a_difference_uncertain(
    record: Record, replay_offline: Replay, read: Callable[[Any], Any], doubt: str
) -> None:
    class ReadingSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            yield {"value": read(response)}

    (result,) = replay_offline(ReadingSpider, record(ProductSpider))

    assert result.outcome is Outcome.UNCERTAIN
    assert doubt in result.doubts[0]


def test_a_thread_can_read_a_hidden_header(
    record: Record, replay_offline: Replay
) -> None:
    class ThreadSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            loop = asyncio.get_running_loop()
            cookie = await loop.run_in_executor(
                None, response.headers.get, "Set-Cookie"
            )
            yield {"size": len(cookie or b"")}

    (result,) = replay_offline(ThreadSpider, record(ThreadSpider))

    assert result.outcome is Outcome.UNCERTAIN


def test_copying_a_response_is_not_reading_it(
    record: Record, replay_offline: Replay
) -> None:
    class CopyingSpider(BrokenProductSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            assert type(response).__name__ == "HtmlResponse"
            assert response.request is not None
            response.request.replace(dont_filter=True)
            yield from super().parse(response.replace(body=response.body))

    (result,) = replay_offline(CopyingSpider, record(ProductSpider))

    assert (result.outcome, result.doubts) == (Outcome.BROKEN, [])


def test_the_text_of_a_binary_response_fails_as_usual(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path
) -> None:
    class BinarySpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            try:
                yield {"text": response.text}
            except AttributeError as error:
                yield {"error": str(error)}

    def serve(request: Request) -> Response:
        return Response(request.url, body=b"\x00", request=request)

    path = record_with(
        crawl, BinarySpider, tmp_path, BLACKBOX_CONTENT_TYPES="*/*,", **offline(serve)
    )
    results = replay_offline(BinarySpider, path)

    assert [result.outcome for result in results] in ([], [Outcome.SAME])


class PostingSpider(ProductSpider):
    async def start(self) -> AsyncIterator[Any]:
        yield Request(self.site.url("/search#top"), method="POST", body=b"q=1")


def test_a_lost_body_matters_only_if_it_was_read(
    record: Record, replay_offline: Replay
) -> None:
    class Broken(PostingSpider):
        price_selector = ".price-old::text"

    class BodySpider(PostingSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            assert response.request is not None
            yield {"body": response.request.body.decode()}

    path = record(PostingSpider)
    (broken,) = replay_offline(Broken, path)
    (read,) = replay_offline(BodySpider, path)

    assert (broken.outcome, broken.doubts) == (Outcome.BROKEN, [])
    assert read.doubts == ["it read response.request.body, which is not saved"]


def test_the_request_is_restored(record: Record, replay_offline: Replay) -> None:
    class RequestSpider(SiteSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product#top"), priority=3)

        def parse(self, response: Response) -> Iterator[Any]:
            request = response.request
            assert request is not None
            yield {"url": request.url, "priority": request.priority}

    (result,) = replay_offline(RequestSpider, record(RequestSpider))

    assert result.outcome is Outcome.SAME
    assert result.items[0]["priority"] == 3


# Inline requests


def test_what_scrapy_adds_to_an_inline_request_is_restored(
    record: Record, replay_offline: Replay
) -> None:
    class RedirectedSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            for path in ("/redirect", "/flaky"):
                inline = await Request(self.site.url(path))
                assert inline.request is not None
                names = ("redirect_urls", "redirect_reasons", "retry_times")
                yield {name: inline.meta.get(name) for name in names} | {
                    "url": inline.request.url,
                    "has_latency": inline.meta["download_latency"] > 0,
                }

    (result,) = replay_offline(RedirectedSpider, record(RedirectedSpider))

    assert (result.outcome, result.error) == (Outcome.SAME, None)
    assert result.items[0]["redirect_reasons"] == [302]
    assert result.items[1]["retry_times"] == 1


def test_an_answer_is_found_without_the_secret_in_its_url(
    record: Record, replay_offline: Replay
) -> None:
    class KeySpider(SiteSpider):
        key: ClassVar[str] = "made-up-1"

        async def parse(self, response: Response) -> AsyncIterator[Any]:
            inline = await Request(self.site.url(f"/api?id=1&api_key={self.key}"))
            yield {"status": inline.status}

    class OtherKeySpider(KeySpider):
        key = "made-up-2"

    (result,) = replay_offline(OtherKeySpider, record(KeySpider))

    assert result.outcome is Outcome.SAME


class PickyFingerprinter:
    """Expects a value that only some requests have."""

    def fingerprint(self, request: Request) -> bytes:
        if request.url.endswith("/stock"):
            raise KeyError("account")
        return fingerprint(request)


def test_a_fingerprinter_that_fails_is_not_needed(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path
) -> None:
    settings = {"REQUEST_FINGERPRINTER_CLASS": PickyFingerprinter}
    path = record_with(crawl, InlineSpider, tmp_path, **settings)

    (result,) = replay_offline(InlineSpider, path, settings)

    assert result.outcome is Outcome.SAME


class ForbiddingMiddleware:
    def process_request(self, request: Request) -> None:
        if "/forbidden" in request.url:
            raise IgnoreRequest("not allowed")


@pytest.mark.parametrize("level", ["full", "failures"])
def test_an_inline_request_that_was_dropped_is_dropped_again(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path, level: str
) -> None:
    class CarefulSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            try:
                await Request(self.site.url("/forbidden"))
            except IgnoreRequest as error:
                yield {"error": str(error)}

    path = record_with(
        crawl,
        CarefulSpider,
        tmp_path,
        BLACKBOX_RECORD=level,
        DOWNLOADER_MIDDLEWARES={ForbiddingMiddleware: 1},
    )

    (result,) = replay_offline(CarefulSpider, path)

    assert result.items == [{"error": "not allowed"}]
    assert result.outcome is Outcome.SAME


class FirstFromCache:
    """Answers only the first request itself, like a cache."""

    def __init__(self) -> None:
        self.is_first = True

    def process_request(self, request: Request) -> Response | None:
        if "/poll" not in request.url or not self.is_first:
            return None
        self.is_first = False
        return HtmlResponse(request.url, body=b"cached", request=request)


def test_answers_without_a_download_keep_their_place(
    crawl: Crawl, replay_offline: Replay, tmp_path: Path
) -> None:
    class PollingSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            for _ in range(2):
                inline: Any = await Request(self.site.url("/poll"))
                yield {"is_cached": inline.body == b"cached"}

    settings = {"DOWNLOADER_MIDDLEWARES": {FirstFromCache: 1}}
    path = record_with(crawl, PollingSpider, tmp_path, **settings)

    (result,) = replay_offline(PollingSpider, path)

    assert result.items == [{"is_cached": True}, {"is_cached": False}]
    assert result.outcome is Outcome.SAME


def test_a_callback_can_await_its_own_request_again(
    record: Record, replay_offline: Replay
) -> None:
    class RepeatingSpider(SiteSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:
            assert response.request is not None
            again = await response.request
            yield {"is_equal": again.body == response.body}

    path = record(RepeatingSpider)
    (result,) = replay_offline(RepeatingSpider, path)

    assert result.items == [{"is_equal": True}]
    assert result.outcome is Outcome.SAME


# Other differences


@dataclass
class ProductItem:
    a: int


def test_another_item_class_is_a_change(record: Record, replay_offline: Replay) -> None:
    class DictSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}

    class ItemSpider(SiteSpider):
        def parse(self, response: Response) -> Iterator[Any]:
            yield ProductItem(1)

    (result,) = replay_offline(ItemSpider, record(DictSpider))

    assert result.outcome is Outcome.CHANGED


def test_a_method_of_scrapy_is_not_called(
    record: Record, replay_offline: Replay
) -> None:
    path = record(ProductSpider)
    change(path, "UPDATE pages SET input_callback = 'close'")

    (result,) = replay_offline(ProductSpider, path)

    assert result.outcome is Outcome.CANNOT_REPLAY


def test_unknown_arguments_are_mentioned(
    record: Record, crawl_thread: CrawlThread
) -> None:
    path = record(ProductSpider)

    report = crawl_thread.run(replay(ProductSpider, path))

    assert "started by a script" in report.notes[0]


@pytest.mark.parametrize("arguments", ['{"n": 5}', '{"crawler": "x"}', "[]"])
def test_damaged_arguments_are_an_error_of_the_recording(
    record: Record, crawl_thread: CrawlThread, arguments: str
) -> None:
    path = record(ProductSpider)
    change(path, f"UPDATE run SET spider_args_json = '{arguments}'")

    with pytest.raises(RecordingError):
        crawl_thread.run(replay(ProductSpider, path))


def test_a_secret_is_not_in_the_error_of_an_unknown_request(
    record: Record, replay_offline: Replay, caplog: pytest.LogCaptureFixture
) -> None:
    class BackgroundSpider(ProductSpider):
        async def parse(self, response: Response) -> AsyncIterator[Any]:  # type: ignore[override]
            url = self.site.url("/x?api_key=made-up-secret")
            try:
                await Request(url)
            except Exception as error:
                logging.getLogger("project").error("failed: %r", error)
            yield {}

    replay_offline(BackgroundSpider, record(ProductSpider))

    messages = [r.getMessage() for r in caplog.records if r.name == "project"]
    assert len(messages) == 1
    assert "made-up-secret" not in messages[0]


def test_a_damaged_body_only_affects_its_own_page(
    record: Record, replay_offline: Replay
) -> None:
    class TwoPagesSpider(ProductSpider):
        async def start(self) -> AsyncIterator[Any]:
            yield Request(self.site.url("/product"))
            yield Request(self.site.url("/slow"), self.parse_long)

        def parse_long(self, response: Response) -> Iterator[Any]:
            yield {"a": 1}

    path = record(TwoPagesSpider)
    # Both pages have the same body, so give one of them a damaged body.
    change(path, "INSERT INTO bodies VALUES ('damaged', 1, x'00')")
    change(path, "UPDATE pages SET body_hash = 'damaged' WHERE url LIKE '%/slow'")

    results = replay_offline(TwoPagesSpider, path)

    assert [r.outcome for r in results] == [Outcome.SAME, Outcome.CANNOT_REPLAY]
    assert "is damaged" in str(results[1].error)
