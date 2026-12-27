"""Measure what recording costs: time, processor time, memory and disk space.

A web server in another process answers after a delay, as a real one does. Each
crawl runs in a new process, and the order alternates, so that a busy computer
affects all levels alike.

Run with: python -m tests.benchmarks.overhead
"""

from __future__ import annotations

import json
import resource
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import median
from typing import Any

from scrapy import Request, Spider
from scrapy.crawler import AsyncCrawlerProcess
from scrapy.http import Response

from scrapy_blackbox import Addon

LEVELS = ("off", "none", "failures", "events", "full", "all bodies")
ROUNDS = 3
PAGES = 400
WAITING_REQUESTS = 50_000

PRODUCT = '<div class="p"><a href="/x">Relay</a><b>9.50</b><i>in stock</i></div>\n'
PAGE = ("<html><body>" + PRODUCT * 600 + "</body></html>").encode()


class SlowSite(BaseHTTPRequestHandler):
    delay = 0.0

    def do_GET(self) -> None:
        time.sleep(self.delay)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(PAGE)))
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, format: str, *args: object) -> None:
        pass


def serve(delay: str) -> None:
    SlowSite.delay = float(delay)
    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowSite)
    print(server.server_port, flush=True)
    server.serve_forever()


class ProductSpider(Spider):
    """Yields 20 items from each page, and follows a link to the next ones."""

    name = "benchmark"
    port = ""

    async def start(self) -> AsyncIterator[Any]:
        for number in range(PAGES):
            url = f"http://127.0.0.1:{self.port}/p/{number}?ref=listing"
            yield Request(url, meta={"number": number})

    def parse(self, response: Response) -> Iterator[Any]:
        for product in response.css(".p")[:20]:
            yield {
                "name": product.css("a::text").get(),
                "price": product.css("b::text").get(),
                "url": response.urljoin(product.css("a::attr(href)").get("")),
            }


class WaitingSpider(Spider):
    """Fills the queue, and stops."""

    name = "waiting"

    async def start(self) -> AsyncIterator[Any]:
        for number in range(WAITING_REQUESTS):
            url = f"http://127.0.0.1:1/category/relays/product-{number:09d}"
            self.crawler.engine.crawl(Request(url, meta={"number": number}))
        await self.crawler.engine.close_async()
        yield {}


def crawl(level: str, spider: str, port: str, folder: str) -> None:
    """Run one crawl in this process, and print the measurements."""
    settings: dict[str, Any] = {
        "ADDONS": {Addon: 500},
        "BLACKBOX_DIR": folder,
        "BLACKBOX_ENABLED": level != "off",
        "CONCURRENT_REQUESTS": 16,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 16,
        "LOG_LEVEL": "ERROR",
        "TELNETCONSOLE_ENABLED": False,
    }
    if level == "all bodies":
        settings["BLACKBOX_BODY"] = "all"
    elif level != "off":
        settings["BLACKBOX_RECORD"] = level
    process = AsyncCrawlerProcess(settings)
    process.crawl(ProductSpider if spider == "product" else WaitingSpider, port=port)
    memory_before = peak_memory()
    started_at, processor_before = time.perf_counter(), time.process_time()
    process.start()
    result = {
        "seconds": time.perf_counter() - started_at,
        "processor": time.process_time() - processor_before,
        "memory": peak_memory() - memory_before,
        "disk": sum(path.stat().st_size for path in Path(folder).rglob("*.db")),
    }
    print(json.dumps(result))


def peak_memory() -> int:
    """The most memory that this process has used, in bytes."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports kilobytes, and macOS bytes.
    return peak if sys.platform == "darwin" else peak * 1024


def run_child(*arguments: str) -> dict[str, float]:
    with tempfile.TemporaryDirectory() as folder:
        output = subprocess.run(
            [sys.executable, "-m", __spec__.name, "crawl", *arguments, folder],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    result: dict[str, float] = json.loads(output)
    return result


def measure(spider: str, delay: float, rounds: int) -> dict[str, dict[str, float]]:
    """The median of every measurement, for each level."""
    server = subprocess.Popen(
        [sys.executable, "-m", __spec__.name, "serve", str(delay)],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert server.stdout is not None
    port = server.stdout.readline().strip()
    results: dict[str, list[dict[str, float]]] = {level: [] for level in LEVELS}
    try:
        for number in range(rounds):
            for level in LEVELS if number % 2 else reversed(LEVELS):
                results[level].append(run_child(level, spider, port))
    finally:
        server.terminate()
        server.wait()
    return {
        level: {name: median(run[name] for run in runs) for name in runs[0]}
        for level, runs in results.items()
    }


def print_costs(title: str, results: dict[str, dict[str, float]], count: int) -> None:
    print(f"\n{title}")
    print(f"{'level':12}{'time':>8}{'':>9}{'processor':>12}{'memory':>10}{'disk':>12}")
    base = results["off"]
    for level, result in results.items():
        slower = result["seconds"] / base["seconds"] - 1
        processor = (result["processor"] - base["processor"]) / count * 1000
        memory = (result["memory"] - base["memory"]) / 1e6
        print(
            f"{level:12}{result['seconds']:7.2f}s{slower:+8.1%}{processor:+9.2f} ms"
            f"{memory:+7.0f} MB{result['disk'] / count:10.0f} B"
        )


def main() -> None:
    print(f"{PAGES} pages of {len(PAGE) // 1000} KB with 20 items each.")
    print("Processor time and disk space are per page or request.")
    paced = measure("product", delay=0.25, rounds=ROUNDS)
    print_costs("A site that answers in 250 ms:", paced, PAGES)
    flat_out = measure("product", delay=0, rounds=ROUNDS)
    print_costs("A site that answers at once:", flat_out, PAGES)
    waiting = measure("waiting", delay=0, rounds=1)
    print_costs(f"{WAITING_REQUESTS:,} waiting requests:", waiting, WAITING_REQUESTS)


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        serve(*sys.argv[2:])
    elif sys.argv[1:2] == ["crawl"]:
        crawl(*sys.argv[2:])
    else:
        main()
