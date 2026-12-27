"""Writes a recording from a background thread, so that the crawl never waits."""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import zlib
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock, Thread
from time import monotonic
from typing import Any

from scrapy_blackbox.store.schema import TABLES, create_script, insert_statement

logger = logging.getLogger(__name__)

Row = dict[str, Any]

ROWS_PER_COMMIT = 500
SECONDS_PER_COMMIT = 1.0
SECONDS_TO_FINISH = 30.0

# What a row costs besides its text.
ROW_COST = 500


@dataclass(frozen=True, slots=True)
class _Entry:
    table: str
    row: Row
    size: int
    body: bytes | None = None


class RunWriter:
    """Owns the file of one run.

    Rows wait in a queue. When they take more memory than ``max_queued_bytes``,
    bodies are refused. At twice that size, rows are refused too.
    """

    def __init__(self, path: Path, max_queued_bytes: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Recordings can hold private data, so only their owner may read them.
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        self.path = path
        self.lost_rows = 0
        self._max_queued_bytes = max_queued_bytes
        self._queue: SimpleQueue[_Entry | None] = SimpleQueue()
        self._queued_bytes = 0
        self._lock = Lock()
        self._has_failed = False
        self._uncommitted_rows = 0
        # The thread is the only user of this connection from here on.
        self._connection = sqlite3.connect(
            path, isolation_level=None, check_same_thread=False
        )
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA synchronous = NORMAL")
        self._connection.executescript(create_script())
        self._thread = Thread(target=self._run, name="blackbox-writer", daemon=True)
        self._thread.start()

    @property
    def queued_bytes(self) -> int:
        return self._queued_bytes

    def write(self, table: str, row: Row) -> bool:
        """Queue a row. Missing columns become NULL. False if it was refused."""
        size = ROW_COST + sum(len(v) for v in row.values() if isinstance(v, str))
        return self._put(_Entry(table, row, size), 2 * self._max_queued_bytes)

    def write_body(self, page: Row, body: bytes) -> bool:
        """Queue a page row together with its body. False if it was refused."""
        size = ROW_COST + len(body)
        return self._put(_Entry("pages", page, size, body), self._max_queued_bytes)

    def close(self) -> None:
        """Save what is queued, and wait for that, but not forever."""
        self._queue.put(None)
        self._thread.join(SECONDS_TO_FINISH)
        if self._thread.is_alive():
            logger.error(
                "The recording %s is not complete. Writing it took longer than %d "
                "seconds.",
                self.path,
                SECONDS_TO_FINISH,
            )

    def _put(self, entry: _Entry, limit: int) -> bool:
        with self._lock:
            if self._has_failed or self._queued_bytes + entry.size > limit:
                return False
            self._queued_bytes += entry.size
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
            entry = self._queue.get()
            if entry is None:
                return
            commit_at = monotonic() + SECONDS_PER_COMMIT
            self._connection.execute("BEGIN")
            for _ in range(ROWS_PER_COMMIT):
                self._write(entry)
                try:
                    entry = self._queue.get(timeout=max(0, commit_at - monotonic()))
                except Empty:
                    break
                if entry is None:
                    is_open = False
                    break
            else:
                # The last entry that was read still has to be written.
                self._write(entry)
            self._connection.execute("COMMIT")
            self._uncommitted_rows = 0

    def _write(self, entry: _Entry) -> None:
        self._uncommitted_rows += 1
        row = dict.fromkeys(TABLES[entry.table]) | entry.row
        if entry.body is not None:
            row["body_hash"] = self._save_body(entry.body)
        self._connection.execute(insert_statement(entry.table), row)
        with self._lock:
            self._queued_bytes -= entry.size

    def _save_body(self, body: bytes) -> str:
        """Save a body, unless an equal one is already there."""
        digest = sha256(body).hexdigest()
        found = self._connection.execute(
            "SELECT 1 FROM bodies WHERE hash = ?", [digest]
        )
        if found.fetchone() is None:
            data = zlib.compress(body, level=1)
            self._connection.execute(
                insert_statement("bodies"),
                {"hash": digest, "original_size": len(body), "data": data},
            )
        return digest

    def _count_lost_rows(self) -> None:
        self.lost_rows += self._uncommitted_rows
        while True:
            try:
                entry = self._queue.get_nowait()
            except Empty:
                return
            self.lost_rows += entry is not None
