"""A small local website, so that no test needs the internet."""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

PRODUCT_PAGE = """
<html><body>
  <h1 class="name">Relay</h1>
  <span class="price">9.50</span>
</body></html>
"""


# How long the server may take to notice that it should stop.
POLL_SECONDS = 0.01
SECRET_COOKIE = "secret-cookie-value"


class Site:
    """The address of the running server and the requests it received."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.hits: Counter[str] = Counter()

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"


class _Handler(BaseHTTPRequestHandler):
    """Routes: /redirect, /flaky (503 once, then 200), /missing (404),
    /slow... (waits a second), /body-slow (only its body takes a while).

    Every other path returns the product page.
    """

    server: _Server

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        site = self.server.site
        site.hits[path] += 1
        if path.startswith("/slow"):
            time.sleep(1)
        if path == "/redirect":
            self._reply(302, location="/product")
        elif path == "/missing":
            self._reply(404)
        elif path == "/flaky" and site.hits[path] == 1:
            self._reply(503)
        else:
            self._reply(200)

    do_POST = do_GET

    def _reply(self, status: int, location: str | None = None) -> None:
        body = PRODUCT_PAGE.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", f"session={SECRET_COOKIE}")
        if location:
            self.send_header("Location", location)
        self.end_headers()
        if self.path.startswith("/body-slow"):
            self.wfile.flush()
            time.sleep(0.3)
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output quiet."""


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.site = Site(self.server_port)


@contextmanager
def running_site() -> Iterator[Site]:
    server = _Server()
    thread = threading.Thread(
        target=server.serve_forever, args=(POLL_SECONDS,), daemon=True
    )
    thread.start()
    try:
        yield server.site
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
