"""Lists the recordings of a spider, and decides which ones can be deleted."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import sqlite3
import time
from collections.abc import Hashable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Any

from scrapy_blackbox.limits import LimitStep
from scrapy_blackbox.store import baseline
from scrapy_blackbox.store.baseline import Baseline, learn, read_accepted_run
from scrapy_blackbox.store.item_counts import CountedRun, ItemHistory, count_items
from scrapy_blackbox.store.protection import (
    Example,
    FillCounts,
    ItemKind,
    last_good_examples,
)
from scrapy_blackbox.store.reader import open_recording

logger = logging.getLogger(__name__)


# Statistics with this start tell the fill rate of a lost field, in percent.
DROPPED_FIELD = "blackbox/dropped_field/"

# Those with this one tell the number of items of a class, if there were too few.
FEW_ITEMS = "blackbox/few_items/"


class RunInUseError(Exception):
    """A recording cannot be deleted, because a program has it open."""


# The writer touches the file of an active run once a minute.
SECONDS_BETWEEN_SIGNS_OF_LIFE = 60
SECONDS_UNTIL_CRASHED = 5 * SECONDS_BETWEEN_SIGNS_OF_LIFE

# A computer that slept leaves an old file although the process still exists.
# After this time, another process probably got the same number.
SECONDS_TO_TRUST_PROCESS = 24 * 60 * 60

# A run on another computer cannot be examined, and the clocks can differ.
SECONDS_UNTIL_CRASHED_ELSEWHERE = 24 * 60 * 60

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


HAS_FAILURES = """
SELECT EXISTS (
    SELECT 1 FROM requests LEFT JOIN pages ON pages.request_id = requests.id
    WHERE requests.callback != 'NO_CALLBACK' AND (
        pages.reasons_json != '[]'
        OR pages.id IS NULL AND requests.state = 'failed' AND requests.id NOT IN (
            SELECT parent_id FROM requests
            WHERE kind = 'retry' AND parent_id IS NOT NULL)))
"""


class Status(StrEnum):
    RUNNING = "running"
    FINISHED = "finished"
    CRASHED = "crashed"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class Run:
    """One recording file."""

    path: Path
    status: Status
    size: int
    row: dict[str, Any] = field(default_factory=dict)
    limit_step: LimitStep = LimitStep.NOTHING
    duration: timedelta | None = None
    # Callbacks with at least one good page that a replay can use.
    good_callbacks: frozenset[str] = frozenset()
    fill_counts: dict[ItemKind, FillCounts] = field(default_factory=dict)
    # Set if the file has another name than the run, such as an export.
    original_id: str | None = None

    @property
    def id(self) -> str:
        return self.original_id or self.path.stem

    def drops(self) -> list[tuple[str, int]]:
        """The fields that the run warned about, with their fill rate in percent."""
        return self._stats_with(DROPPED_FIELD)

    def few_items(self) -> list[tuple[str, int]]:
        """The item classes that the run warned about, with the number of items."""
        return self._stats_with(FEW_ITEMS)

    def _stats_with(self, start: str) -> list[tuple[str, int]]:
        try:
            stats = json.loads(self.row["stats_json"] or "{}")
        except (KeyError, ValueError):
            return []
        return sorted(
            (name[len(start) :], value)
            for name, value in stats.items()
            if name.startswith(start)
        )

    @property
    def spider_args(self) -> Any:
        """The arguments of the spider, or None if they are not known."""
        try:
            return json.loads(self.row["spider_args_json"] or "null")
        except (KeyError, ValueError):
            return None

    @property
    def dropped_fields(self) -> list[str]:
        return [name for name, _ in self.drops()]

    @property
    def can_be_deleted(self) -> bool:
        return self.status in (Status.FINISHED, Status.CRASHED)


def folder_name(spider_name: str) -> str:
    """The folder of a spider. Different names always have different folders.

    A name can hold any character, also a "/". Some file systems do not
    distinguish upper and lower case.
    """
    if re.fullmatch(r"[a-z0-9_\-]+", spider_name):
        return spider_name
    readable = re.sub(r"[^\w\-]+", "_", spider_name)
    digest = sha256(spider_name.encode("utf-8", "replace")).hexdigest()
    return f"{readable}-{digest[:8]}"


def list_runs(folder: Path) -> list[Run]:
    """The recordings in the folder of a spider, the newest first."""
    # The names start with the time in UTC.
    return [read_run(path) for path in sorted(folder.glob("*.db"), reverse=True)]


def list_finished_runs(folder: Path) -> list[Run]:
    """Only what is needed to learn from them, so this is quick.

    A run that is active or was killed still has a journal, which can be large.
    """
    paths = sorted(folder.glob("*.db"), reverse=True)
    has_ended = (path for path in paths if not Path(f"{path}-wal").exists())
    runs = (read_run(path, only_counts=True) for path in has_ended)
    return [run for run in runs if run.status is Status.FINISHED]


def count_rows(run: Run) -> dict[str, int]:
    """How much a run saved. This reads the whole file."""
    with open_recording(run.path) as connection:
        return dict(connection.execute(COUNTS).fetchone())


def has_failures(run: Run) -> bool:
    """Whether a page of a callback failed, or fields or items were lost."""
    with open_recording(run.path) as connection:
        (has_failed,) = connection.execute(HAS_FAILURES).fetchone()
    return bool(has_failed or run.dropped_fields or run.few_items())


def protected_runs(runs: list[Run]) -> set[Path]:
    """The runs that hold the last good pages of a callback, or show what is normal.

    ``runs`` must be the newest first, as from ``list_runs``.
    """
    examples = [
        Example(run.path, run.good_callbacks, run.fill_counts)
        for run in reversed(runs)
        if run.can_be_deleted
    ]
    needed = last_good_examples(examples) | find_baseline(runs, warns=False).runs
    needed |= _runs_with_normal_counts(runs)
    return {run.path for run in runs if run.path in needed}


def find_baseline(runs: list[Run], *, warns: bool = True) -> Baseline:
    """How often the fields of a spider are normally filled.

    ``runs`` must be the newest first, as from ``list_runs``.
    """
    accepted, usable = _usable_runs(runs, warns)
    return learn(
        baseline.Example(
            run.path,
            run.fill_counts,
            frozenset() if run.id == accepted else frozenset(run.dropped_fields),
        )
        for run in usable
    )


def find_item_history(
    runs: list[Run], spider_args: Any, *, warns: bool = True
) -> ItemHistory:
    """How many items a spider normally yields with these arguments.

    ``runs`` must be the newest first, as from ``list_runs``.
    """
    accepted, usable = _usable_runs(runs, warns)
    return ItemHistory(
        CountedRun(
            run.path,
            count_items(run.fill_counts),
            frozenset() if run.id == accepted else frozenset(dict(run.few_items())),
        )
        for run in usable
        # Such as one category. The other runs cannot be compared with it.
        if run.spider_args == spider_args
        # It stopped counting.
        and run.limit_step is not LimitStep.EVERYTHING
    )


def _runs_with_normal_counts(runs: list[Run]) -> set[Hashable]:
    """While items are missing, the runs that still had them must not be deleted."""
    needed: set[Hashable] = set()
    for run in runs:
        for item_class, _ in run.few_items():
            history = find_item_history(runs, run.spider_args, warns=False)
            needed |= history.newest_runs(item_class)
    return needed


def _usable_runs(runs: list[Run], warns: bool) -> tuple[str, list[Run]]:
    """The accepted run, and the runs that show what is normal, the oldest first."""
    finished = [run for run in reversed(runs) if run.status is Status.FINISHED]
    if not finished:
        return "", []
    accepted = _accepted_run(finished, warns)
    # The names start with the time.
    usable = [run for run in finished if run.id >= accepted]
    # A crawl that was stopped only saw some pages. But some spiders always stop at a
    # limit, and then such runs are all there is.
    reasons = {run.id: run.row.get("finish_reason") for run in usable}
    complete = {name for name, reason in reasons.items() if reason == "finished"}
    stopped = {name for name, reason in reasons.items() if reason != "shutdown"}
    wanted = {accepted} | (complete or stopped)
    return accepted, [run for run in usable if run.id in wanted]


def _accepted_run(oldest_first: list[Run], warns: bool) -> str:
    """The id of the run that the user called normal, or an empty text."""
    try:
        accepted = read_accepted_run(oldest_first[0].path.parent)
        if accepted > oldest_first[-1].id:
            raise ValueError(f"there is no run {accepted}")
    except (OSError, ValueError, RecursionError) as error:
        if warns:
            logger.warning("Cannot use the run that was accepted as normal: %s", error)
        return ""
    return accepted


def runs_to_delete(runs: list[Run], keep: int) -> list[Run]:
    """The old runs beyond the number to keep, without the protected ones."""
    protected = protected_runs(runs)
    ended = [run for run in runs if run.can_be_deleted]
    return [run for run in ended[keep:] if run.path not in protected]


def delete_run(run: Run) -> None:
    """Delete the files of a run. It is no error if they are gone already.

    Raises ``RunInUseError`` if the run is still being recorded, whatever its
    status says. A computer that slept for days makes an active run look like a
    crashed one.
    """
    if not run.path.exists():
        return
    uri = f"{run.path.absolute().as_uri()}?mode=rw"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as connection:
            # Fails if another connection uses the journal of an active run.
            connection.execute("PRAGMA journal_mode = DELETE")
    except sqlite3.OperationalError as error:
        if not run.path.exists():
            # Another process deleted it at the same time.
            return
        if "locked" in str(error):
            raise RunInUseError(f"{run.path} is in use") from error
        raise
    for suffix in ("", "-wal", "-shm"):
        run.path.with_name(run.path.name + suffix).unlink(missing_ok=True)
    for unfinished in run.path.parent.glob(f".{run.path.stem}*.part"):
        unfinished.unlink(missing_ok=True)
    for suffix in (".html", "-replay.html"):
        # Its reports are of no use without it.
        run.path.with_name(run.path.stem + suffix).unlink(missing_ok=True)


def clean_folder(folder: Path, keep: int) -> None:
    """Delete the old runs of a spider. Never raises an error."""
    try:
        old_runs = runs_to_delete(list_runs(folder), keep)
    except Exception:
        logger.exception("Cannot read the recordings in %s", folder)
        return
    for run in old_runs:
        try:
            delete_run(run)
        except Exception as error:
            logger.warning("Cannot delete the old recording %s: %r", run.path, error)
        else:
            logger.info("Deleted the old recording %s", run.path)


def read_run(path: Path, *, only_counts: bool = False) -> Run:
    """Read a recording. A damaged one has the status ``UNREADABLE``."""
    size = 0
    try:
        size = path.stat().st_size
        with open_recording(path) as connection:
            (row,) = connection.execute("SELECT * FROM run").fetchall()
            return Run(
                path=path,
                status=_status(path, row),
                size=size,
                row=dict(row),
                limit_step=LimitStep(row["limit_step"] or 0),
                duration=_duration(row),
                good_callbacks=frozenset()
                if only_counts
                else _good_callbacks(connection, row),
                fill_counts=_fill_counts(connection),
            )
    except Exception as error:
        # One damaged file must not hide the others. It is never deleted.
        logger.debug("Cannot read %s: %r", path, error)
        return Run(path, Status.UNREADABLE, size)


def _duration(row: Any) -> timedelta | None:
    if row["started_at"] is None or row["finished_at"] is None:
        return None
    started_at = datetime.fromisoformat(row["started_at"])
    return datetime.fromisoformat(row["finished_at"]) - started_at


def _good_callbacks(connection: sqlite3.Connection, row: Any) -> frozenset[str]:
    if row["good_callbacks_json"] is not None:
        return frozenset(json.loads(row["good_callbacks_json"]))
    return frozenset(name for (name,) in connection.execute(GOOD_CALLBACKS))


def _fill_counts(connection: sqlite3.Connection) -> dict[ItemKind, FillCounts]:
    counts: dict[ItemKind, FillCounts] = {}
    for row in connection.execute("SELECT * FROM field_stats"):
        kind = (row["callback"], row["item_class"])
        known = counts.setdefault(kind, FillCounts(row["items"]))
        known.filled[row["field"]] = row["filled"]
    return counts


def _status(path: Path, row: Any) -> Status:
    if row["finished_at"] is not None:
        return Status.FINISHED
    silence = time.time() - path.stat().st_mtime
    if silence < SECONDS_UNTIL_CRASHED:
        return Status.RUNNING
    if row["hostname"] != platform.node():
        is_crashed = silence >= SECONDS_UNTIL_CRASHED_ELSEWHERE
    else:
        is_crashed = silence >= SECONDS_TO_TRUST_PROCESS or not _exists(row["pid"])
    return Status.CRASHED if is_crashed else Status.RUNNING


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
