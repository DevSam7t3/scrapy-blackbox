"""Writes a recording from a background thread, so that the crawl never waits."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import zlib
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock, Thread
from time import monotonic
from typing import Any

from scrapy_blackbox.store.runs import SECONDS_BETWEEN_SIGNS_OF_LIFE
from scrapy_blackbox.store.schema import TABLES, create_script, insert_statement

logger = logging.getLogger(__name__)

Row = dict[str, Any]

ROWS_PER_COMMIT = 5000
SECONDS_PER_COMMIT = 1.0
SECONDS_TO_FINISH = 30.0

# How long to wait while another program locks the file.
SECONDS_FOR_LOCK = 30.0

BODIES_PER_STATEMENT = 100

# What a row costs besides its text.
ROW_COST = 500
ROW_COST_ON_DISK = 100

# Errors of a single value. Any other error means that the file is unusable.
DATA_ERRORS = (
    ValueError,
    OverflowError,
    TypeError,
    sqlite3.DataError,
    sqlite3.InterfaceError,
)


@dataclass(frozen=True, slots=True)
class _Entry:
    table: str
    row: Row
    size: int
    body: bytes | None = None

    @property
    def size_on_disk(self) -> int:
        """An estimate. Bodies are compressed."""
        text = self.size - ROW_COST
        return ROW_COST_ON_DISK + (text if self.body is None else text // 4)


class RunWriter:
    """Owns the file of one run.

    Rows wait in a queue. When they take more memory than ``max_queued_bytes``,
    bodies are refused, those of failed pages a little later. At twice that size, rows
    are refused too.
    """

    def __init__(self, path: Path, max_queued_bytes: int) -> None:
        self.path = path
        self.lost_rows = 0
        self._saved_bytes = 0
        self._queued_bytes_on_disk = 0
        self._max_queued_bytes = max_queued_bytes
        self._queue: SimpleQueue[_Entry | None] = SimpleQueue()
        self._queued_bytes = 0
        self._lock = Lock()
        self._has_failed = False
        self._rows_in_batch = 0
        self._last_sign_of_life = monotonic()
        # Which bodies are in the file already.
        self._saved_bodies: set[bytes] = set()

        path.parent.mkdir(parents=True, exist_ok=True)
        # Recordings can hold private data, so only their owner may read them.
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        try:
            self._connection = _create_database(path)
        except Exception:
            # An empty file would look like a damaged recording.
            path.unlink()
            raise
        # The thread is the only user of the connection from here on.
        self._thread = Thread(target=self._run, name="blackbox-writer", daemon=True)
        self._thread.start()

    @property
    def queued_bytes(self) -> int:
        return self._queued_bytes

    @property
    def expected_file_size(self) -> int:
        """The size of the file once everything in the queue is saved."""
        return self._saved_bytes + self._queued_bytes_on_disk

    def write(self, table: str, row: Row, *, is_essential: bool = False) -> bool:
        """Queue a row. Missing columns become NULL. False if it was refused.

        An essential row is accepted even if the queue is full.
        """
        size = ROW_COST + sum(len(v) for v in row.values() if isinstance(v, str))
        limit = None if is_essential else 2 * self._max_queued_bytes
        return self._put(_Entry(table, row, size), limit)

    def write_body(self, page: Row, body: bytes, *, has_failed: bool = False) -> bool:
        """Queue a page row together with its body. False if it was refused.

        There is some more room for the bodies of failed pages.
        """
        size = ROW_COST + len(body)
        limit = self._max_queued_bytes
        if has_failed:
            limit += limit // 2
        return self._put(_Entry("pages", page, size, body), limit)

    def close(self) -> bool:
        """Save what is queued. Return whether the recording is complete.

        This waits for the thread, but not forever.
        """
        self._queue.put(None)
        self._thread.join(SECONDS_TO_FINISH)
        if self._thread.is_alive():
            with self._lock:
                self._has_failed = True
                # Without the None that this method put in the queue.
                self.lost_rows += self._rows_in_batch + self._queue.qsize() - 1
            logger.error(
                "The recording %s is not complete. Writing it took longer than %d "
                "seconds.",
                self.path,
                SECONDS_TO_FINISH,
            )
        if not self.path.exists():
            logger.error("The recording %s was deleted during the run.", self.path)
            return False
        return not self._has_failed and self.lost_rows == 0

    def _put(self, entry: _Entry, limit: int | None) -> bool:
        with self._lock:
            is_full = limit is not None and self._queued_bytes + entry.size > limit
            if self._has_failed or is_full:
                return False
            self._queued_bytes += entry.size
            self._queued_bytes_on_disk += entry.size_on_disk
        self._queue.put(entry)
        return True

    def _run(self) -> None:
        try:
            self._write_until_closed()
            # One plain file is easier to copy than a file with a journal.
            with contextlib.suppress(sqlite3.OperationalError):
                # Somebody is reading the file, and it is complete anyway.
                self._connection.execute("PRAGMA journal_mode = DELETE")
        except Exception:
            with self._lock:
                self._has_failed = True
            logger.exception(
                "Cannot write the recording %s. The rest of the run is not recorded.",
                self.path,
            )
            self._count_lost_rows()
        finally:
            self._connection.close()

    def _write_until_closed(self) -> None:
        is_open = True
        while is_open:
            batch, is_open = self._next_batch()
            self._rows_in_batch = len(batch)
            self._connection.execute("BEGIN")
            self._write_batch(batch)
            self._connection.execute("COMMIT")
            self._rows_in_batch = 0
            self._show_sign_of_life()
            saved_bytes = self._size()
            with self._lock:
                self._saved_bytes = saved_bytes
                self._queued_bytes -= sum(entry.size for entry in batch)
                self._queued_bytes_on_disk -= sum(e.size_on_disk for e in batch)

    def _next_batch(self) -> tuple[list[_Entry], bool]:
        """Collect rows for a commit, and say whether more can follow."""
        batch: list[_Entry] = []
        size = 0
        # A batch leaves the queue when it is written, so a large one would soon
        # fill the queue.
        max_size = self._max_queued_bytes // 8
        entry = self._wait_for_entry()
        commit_at = monotonic() + SECONDS_PER_COMMIT
        while entry is not None:
            batch.append(entry)
            size += entry.size
            # The row of the run tells other processes that this run exists.
            is_urgent = entry.table == "run"
            if is_urgent or len(batch) >= ROWS_PER_COMMIT or size >= max_size:
                return batch, True
            try:
                entry = self._queue.get(timeout=max(0, commit_at - monotonic()))
            except Empty:
                return batch, True
        return batch, False

    def _wait_for_entry(self) -> _Entry | None:
        while True:
            try:
                return self._queue.get(timeout=SECONDS_BETWEEN_SIGNS_OF_LIFE)
            except Empty:
                self._show_sign_of_life()

    def _show_sign_of_life(self) -> None:
        """Tell other processes that this run is active, so nobody deletes it."""
        if monotonic() - self._last_sign_of_life >= SECONDS_BETWEEN_SIGNS_OF_LIFE:
            os.utime(self.path)
            self._last_sign_of_life = monotonic()

    def _size(self) -> int:
        (pages,) = self._connection.execute("PRAGMA page_count").fetchone()
        (page_size,) = self._connection.execute("PRAGMA page_size").fetchone()
        return int(pages * page_size)

    def _write_batch(self, batch: list[_Entry]) -> None:
        self._save_bodies(batch)
        rows_by_table: dict[str, list[Row]] = {}
        for entry in batch:
            rows_by_table.setdefault(entry.table, []).append(entry.row)
        for table, rows in rows_by_table.items():
            try:
                self._insert(table, rows)
            except DATA_ERRORS:
                # Find the bad row, and save the others.
                self._insert_one_by_one(table, rows)

    def _insert(self, table: str, rows: list[Row]) -> None:
        """Insert all rows with one statement.

        Python lets the crawl continue after every statement, and it can take 5 ms
        until this thread may run again. One statement for each row would fall far
        behind a busy crawl.
        """
        columns = TABLES[table]
        data = [[_storable(row.get(name)) for name in columns] for row in rows]
        self._connection.execute(insert_statement(table), [json.dumps(data)])

    def _insert_one_by_one(self, table: str, rows: list[Row]) -> None:
        for row in rows:
            try:
                self._insert(table, [row])
            except DATA_ERRORS as error:
                self.lost_rows += 1
                logger.warning("Cannot save a row of %s: %r", table, error)

    def _save_bodies(self, batch: list[_Entry]) -> None:
        """Save each different body once, and point the page rows to them."""
        new: dict[bytes, tuple[str, int, bytes]] = {}
        for entry in batch:
            if entry.body is None:
                continue
            digest = sha256(entry.body).digest()
            entry.row["body_hash"] = digest.hex()
            if digest not in self._saved_bodies and digest not in new:
                data = zlib.compress(entry.body, level=1)
                new[digest] = (digest.hex(), len(entry.body), data)
        rows = list(new.values())
        for start in range(0, len(rows), BODIES_PER_STATEMENT):
            chunk = rows[start : start + BODIES_PER_STATEMENT]
            values = ", ".join(["(?, ?, ?)"] * len(chunk))
            self._connection.execute(
                f"INSERT INTO bodies (hash, original_size, data) VALUES {values}",
                [value for row in chunk for value in row],
            )
        self._saved_bodies.update(new)

    def _count_lost_rows(self) -> None:
        self.lost_rows += self._rows_in_batch
        while True:
            try:
                entry = self._queue.get_nowait()
            except Empty:
                return
            self.lost_rows += entry is not None


def _create_database(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        path,
        timeout=SECONDS_FOR_LOCK,
        isolation_level=None,
        check_same_thread=False,
    )
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.executescript(create_script())
    except Exception:
        connection.close()
        raise
    return connection


def _storable(value: Any) -> Any:
    """Replace what SQLite refuses: broken Unicode, and numbers without a value."""
    if isinstance(value, str) and not value.isascii():
        return value.encode("utf-8", "backslashreplace").decode()
    if isinstance(value, float) and not isfinite(value):
        return None
    return value
