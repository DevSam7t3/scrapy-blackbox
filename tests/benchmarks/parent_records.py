"""Measure the memory that waiting parent records need.

At the "failures" level, each open request keeps a small record that points to
its parent's record, so a failure can be saved with its full chain.

Run with: python -m tests.benchmarks.parent_records
"""

from __future__ import annotations

import gc
import tracemalloc
from dataclasses import dataclass

from scrapy import Request

OPEN_REQUESTS = 1_000_000
CHILDREN_PER_PAGE = 50
SAMPLE_REQUESTS = 50_000


@dataclass(slots=True)
class ParentRecord:
    id: int
    url: str
    callback: str
    status: int | None
    parent: ParentRecord | None


def product_url(number: int) -> str:
    return f"https://shop.example/category/relays/product-{number:09d}?ref=listing"


def build_records(count: int) -> dict[int, ParentRecord]:
    """Records are found by request id, because a disk queue replaces requests."""
    first_id = Request("https://shop.example").id
    records: dict[int, ParentRecord] = {}
    parent: ParentRecord | None = None
    for number in range(count):
        if number % CHILDREN_PER_PAGE == 0:
            page_id = first_id + count + number
            parent = ParentRecord(
                page_id, product_url(page_id), "parse_listing", 200, parent=None
            )
        request_id = first_id + number
        records[request_id] = ParentRecord(
            request_id, product_url(number), "parse_product", None, parent
        )
    return records


def build_requests(count: int) -> list[Request]:
    return [Request(product_url(number)) for number in range(count)]


def main() -> None:
    gc.collect()
    tracemalloc.start()
    records = build_records(OPEN_REQUESTS)
    record_bytes, _ = tracemalloc.get_traced_memory()
    print(f"{len(records):,} records: {record_bytes / 1e6:.0f} MB")
    print(f"per record: {record_bytes / len(records):.0f} bytes")

    del records
    gc.collect()
    before, _ = tracemalloc.get_traced_memory()
    requests = build_requests(SAMPLE_REQUESTS)
    after, _ = tracemalloc.get_traced_memory()
    print(f"per Scrapy request: {(after - before) / len(requests):.0f} bytes")


if __name__ == "__main__":
    main()
