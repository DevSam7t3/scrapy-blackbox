"""Lists the recordings of a spider, and decides which ones can be deleted."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from scrapy_blackbox.store.reader import RecordingError, open_recording

logger = logging.getLogger(__name__)

# The writer touches the file of an active run once a minute.
SECONDS_BETWEEN_SIGNS_OF_LIFE = 60
SECONDS_UNTIL_CRASHED = 5 * SECONDS_BETWEEN_SIGNS_OF_LIFE

# A computer that slept leaves an old file although the process still exists.
# After this time, another process probably got the same number.
SECONDS_TO_TRUST_PROCESS = 24 * 60 * 60

# A field is normally filled if it was filled in this share of the items.
NORMAL_FILL_RATE = 0.95
# A field was lost if its fill rate fell by this much.
SUSPICIOUS_DROP = 0.20
# With fewer items, a run cannot prove that all is well.
ENOUGH_ITEMS = 50

# Callbacks with a good page whose body is saved, for a run that crashed.
GOOD_CALLBACKS = """
SELECT DISTINCT requests.callback
FROM pages JOIN requests ON requests.id = pages.request_id
WHERE pages.body_state = 'saved' AND pages.reasons_json = '[]'
    AND pages.is_finished AND pages.input_callback IS NOT NULL
"""

COUNTS = """
SELECT
    (SELECT COUNT(*) FROM requests) AS requests,
    (SELECT COUNT(*) FROM pages) AS pages,
    (SELECT COUNT(*) FROM pages WHERE reasons_json != '[]')
        + (SELECT COUNT(*) FROM requests WHERE state = 'failed'
            AND id NOT IN (SELECT parent_id FROM requests
                WHERE kind = 'retry' AND parent_id IS NOT NULL))
        AS failures,
    (SELECT COUNT(*) FROM items) AS items
"""


class Status(StrEnum):
    RUNNING = "running"
    FINISHED = "finished"
    CRASHED = "crashed"
    UNREADABLE = "unreadable"


# (callback, item class) and the name of a field.
ItemKind = tuple[str, str]


@dataclass(frozen=True, slots=True)
class FillCounts:
    """How many items of a kind a run yielded, and how often fields were filled."""

    items: int = 0
    filled: dict[str, int] = field(default_factory=dict)

    def rate(self, name: str) -> float:
        return self.filled.get(name, 0) / self.items if self.items else 0.0


@dataclass(frozen=True, slots=True)
class Run:
    """One recording file."""

    path: Path
    status: Status
    size: int
    row: dict[str, Any] = field(default_factory=dict)
    # Callbacks with at least one good page that a replay can use.
    good_callbacks: frozenset[str] = frozenset()
    fill_counts: dict[ItemKind, FillCounts] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.path.stem

    @property
    def can_be_deleted(self) -> bool:
        return self.status in (Status.FINISHED, Status.CRASHED)


def folder_name(spider_name: str) -> str:
    """The folder of a spider, whose name can hold any character, also a "/"."""
    return re.sub(r"[^\w\-]+", "_", spider_name)


def list_runs(folder: Path) -> list[Run]:
    """The recordings in the folder of a spider, the newest first."""
    # The names start with the time in UTC.
    return [_read_run(path) for path in sorted(folder.glob("*.db"), reverse=True)]


def count_rows(run: Run) -> dict[str, int]:
    """How much a run saved. This reads the whole file."""
    with open_recording(run.path) as connection:
        return dict(connection.execute(COUNTS).fetchone())


def protected_runs(runs: Iterable[Run]) -> set[Path]:
    """The runs that hold the last good pages of a callback.

    These are the examples to compare with when a site changes. ``runs`` must be
    the newest first, as from ``list_runs``.
    """
    oldest_first = [run for run in reversed(list(runs)) if run.can_be_deleted]
    protected: set[Path] = set()
    for callback in {name for run in oldest_first for name in run.good_callbacks}:
        with_examples = [run for run in oldest_first if callback in run.good_callbacks]
        trusted = with_examples[0]
        for run in with_examples[1:]:
            if _can_replace(trusted, run, callback):
                trusted = run
        # The newest is kept as well, in case the site really changed.
        protected |= {trusted.path, with_examples[-1].path}
    return protected


def runs_to_delete(runs: list[Run], keep: int) -> list[Run]:
    """The old runs beyond the number to keep, without the protected ones."""
    protected = protected_runs(runs)
    ended = [run for run in runs if run.can_be_deleted]
    return [run for run in ended[keep:] if run.path not in protected]


def delete_run(run: Run) -> None:
    for suffix in ("-wal", "-shm", ""):
        run.path.with_name(run.path.name + suffix).unlink(missing_ok=True)


def clean_folder(folder: Path, keep: int) -> None:
    """Delete the old runs of a spider. Never raises an error."""
    try:
        for run in runs_to_delete(list_runs(folder), keep):
            delete_run(run)
            logger.info("Deleted the old recording %s", run.path)
    except Exception:
        logger.exception("Cannot delete old recordings in %s", folder)


def _can_replace(trusted: Run, newer: Run, callback: str) -> bool:
    """Whether a newer run is as good an example as the trusted one.

    A page whose price silently became empty looks like a good page. The fill
    rates of a whole run show it.
    """
    for kind, before in trusted.fill_counts.items():
        if kind[0] != callback:
            continue
        now = newer.fill_counts.get(kind, FillCounts())
        if now.items < min(ENOUGH_ITEMS, before.items):
            return False
        for name in before.filled:
            was_normal = before.rate(name) >= NORMAL_FILL_RATE
            if was_normal and before.rate(name) - now.rate(name) >= SUSPICIOUS_DROP:
                return False
    return True


def _read_run(path: Path) -> Run:
    size = 0
    try:
        size = path.stat().st_size
        with open_recording(path) as connection:
            (row,) = connection.execute("SELECT * FROM run").fetchall()
            saved = row["good_callbacks_json"]
            good_callbacks = (
                [name for (name,) in connection.execute(GOOD_CALLBACKS)]
                if saved is None
                else json.loads(saved)
            )
            fill_counts: dict[ItemKind, FillCounts] = {}
            for counts in connection.execute("SELECT * FROM field_stats"):
                kind = (counts["callback"], counts["item_class"])
                known = fill_counts.setdefault(kind, FillCounts(counts["items"]))
                known.filled[counts["field"]] = counts["filled"]
    except (OSError, RecordingError):
        return Run(path, Status.UNREADABLE, size)
    return Run(
        path,
        _status(path, row),
        size,
        dict(row),
        frozenset(good_callbacks),
        fill_counts,
    )


def _status(path: Path, row: Any) -> Status:
    if row["finished_at"] is not None:
        return Status.FINISHED
    silence = time.time() - path.stat().st_mtime
    if silence < SECONDS_UNTIL_CRASHED:
        return Status.RUNNING
    is_here = row["hostname"] == platform.node()
    if is_here and silence < SECONDS_TO_TRUST_PROCESS and _exists(row["pid"]):
        return Status.RUNNING
    return Status.CRASHED


def _exists(pid: int) -> bool:
    if os.name == "nt":
        # There, os.kill would stop the process.
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # It exists, but belongs to somebody else.
        return True
    return True
