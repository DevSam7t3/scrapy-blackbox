from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from scrapy_blackbox.store.runs import (
    SECONDS_TO_TRUST_PROCESS,
    SECONDS_UNTIL_CRASHED,
    FillCounts,
    Run,
    Status,
    clean_folder,
    count_rows,
    folder_name,
    list_runs,
    protected_runs,
    runs_to_delete,
)
from scrapy_blackbox.store.writer import RunWriter

PRODUCT = ("parse", "ProductItem")


def run(
    number: int,
    price: float | None,
    items: int = 100,
    status: Status = Status.FINISHED,
    callback: str = "parse",
) -> Run:
    """A run whose items have a name, and a price in this share of the items.

    Without a price, no page of the run is good.
    """
    path = Path(f"{number:03}.db")
    if price is None:
        return Run(path, status, 0)
    counts = FillCounts(items, {"name": items, "price": round(items * price)})
    kind = (callback, "ProductItem")
    return Run(path, status, 0, {}, frozenset({callback}), {kind: counts})


def protected(*oldest_first: Run) -> list[int]:
    paths = protected_runs(reversed(oldest_first))
    return sorted(int(path.stem) for path in paths)


def test_only_the_newest_good_run_is_protected() -> None:
    assert protected(run(1, 1), run(2, 1), run(3, 0.98)) == [3]


def test_runs_without_good_pages_do_not_take_over() -> None:
    assert protected(run(1, 1), run(2, None), run(3, None)) == [1]


def test_a_silently_broken_run_does_not_take_over() -> None:
    assert protected(run(1, 1), run(2, 0), run(3, 0), run(4, 0.79)) == [1, 4]


def test_a_repaired_run_takes_over_again() -> None:
    assert protected(run(1, 1), run(2, 0), run(3, 1)) == [3]


def test_a_small_drop_is_normal() -> None:
    assert protected(run(1, 1), run(2, 0.85)) == [2]


def test_a_field_that_is_often_empty_says_nothing() -> None:
    assert protected(run(1, 0.9), run(2, 0.1)) == [2]


def test_a_run_with_few_items_cannot_prove_that_all_is_well() -> None:
    assert protected(run(1, 1, items=100), run(2, 1, items=10)) == [1, 2]
    # But small runs replace each other, or the first would stay forever.
    assert protected(run(1, 1, items=10), run(2, 1, items=10)) == [2]
    assert protected(run(1, 1, items=10), run(2, 1, items=100)) == [2]
    assert protected(run(1, 1, items=10), run(2, 0, items=10)) == [1, 2]


def test_an_item_class_that_disappears_is_suspicious() -> None:
    gone = Run(Path("002.db"), Status.FINISHED, 0, {}, frozenset({"parse"}), {})

    assert protected(run(1, 1), gone) == [1, 2]


def test_each_callback_keeps_its_own_example() -> None:
    assert protected(run(1, 1, callback="parse_old"), run(2, 1), run(3, 1)) == [1, 3]


def test_only_old_runs_that_have_ended_are_deleted() -> None:
    newest_first = [
        run(7, None, status=Status.RUNNING),
        run(6, None),
        run(5, None, status=Status.CRASHED),
        run(4, None, status=Status.UNREADABLE),
        run(3, None, status=Status.RUNNING),
        run(2, 1),
        run(1, None),
        run(0, None, status=Status.CRASHED),
    ]

    chosen = [int(r.id) for r in runs_to_delete(newest_first, keep=2)]

    assert chosen == [1, 0]


@pytest.mark.parametrize("name", ["shop/../../x", "a b", "ü", "..", "x.db"])
def test_the_folder_of_a_spider_is_always_one_level(name: str) -> None:
    folder = folder_name(name)

    assert folder not in ("", ".", "..")
    assert Path(folder).name == folder


# Reading real files


def write_run(path: Path, **row: Any) -> None:
    writer = RunWriter(path, 10**6)
    defaults = {"pid": os.getpid(), "hostname": platform.node(), "spider": "shop"}
    writer.write("run", {"run_id": path.stem} | defaults | row)
    writer.close()


def set_age(path: Path, seconds: float) -> None:
    os.utime(path, (time.time() - seconds,) * 2)


def dead_process() -> int:
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()
    return process.pid


@pytest.mark.parametrize(
    ("row", "age", "status"),
    [
        ({"finished_at": "2026-12-27"}, 0, "finished"),
        ({}, 0, "running"),
        ({"pid": dead_process()}, 0, "running"),
        ({"pid": dead_process()}, SECONDS_UNTIL_CRASHED + 1, "crashed"),
        # The computer slept.
        ({}, SECONDS_UNTIL_CRASHED + 1, "running"),
        # Another process has the same number by now.
        ({}, SECONDS_TO_TRUST_PROCESS + 1, "crashed"),
        ({"hostname": "elsewhere"}, SECONDS_UNTIL_CRASHED + 1, "crashed"),
    ],
)
def test_the_status_of_a_run(
    tmp_path: Path, row: dict[str, Any], age: float, status: str
) -> None:
    write_run(tmp_path / "1.db", **row)
    set_age(tmp_path / "1.db", age)

    (found,) = list_runs(tmp_path)

    assert found.status == status


def test_a_file_that_is_not_a_recording_is_never_deleted(tmp_path: Path) -> None:
    (tmp_path / "0.db").write_text("notes")
    (tmp_path / "1.db").touch()
    write_run(tmp_path / "2.db", finished_at="2026-12-27")

    clean_folder(tmp_path, keep=0)

    assert sorted(path.name for path in tmp_path.iterdir()) == ["0.db", "1.db"]


def test_cleaning_a_folder_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise PermissionError

    write_run(tmp_path / "1.db", finished_at="2026-12-27")
    monkeypatch.setattr(Path, "unlink", fail)

    clean_folder(tmp_path, keep=0)

    assert "Cannot delete old recordings" in caplog.text


def test_good_callbacks_of_a_crashed_run_are_found(tmp_path: Path) -> None:
    writer = RunWriter(tmp_path / "1.db", 10**6)
    writer.write("run", {"run_id": "1", "pid": 0, "hostname": "elsewhere"})
    pages = [
        ("parse", "saved", []),
        ("parse_bad", "saved", ["empty_output"]),
        ("parse_small", "sampled_out", []),
    ]
    for number, (callback, body_state, reasons) in enumerate(pages):
        writer.write("requests", {"id": str(number), "callback": callback})
        page = {
            "id": number,
            "request_id": str(number),
            "body_state": body_state,
            "reasons_json": json.dumps(reasons),
            "is_finished": True,
            "input_callback": callback,
        }
        writer.write("pages", page)
    writer.close()

    (found,) = list_runs(tmp_path)

    assert found.good_callbacks == {"parse"}


def test_failures_are_counted_once(tmp_path: Path) -> None:
    writer = RunWriter(tmp_path / "1.db", 10**6)
    writer.write("run", {"run_id": "1"})
    requests = [
        ("1", None, "start", "failed"),
        ("2", "1", "retry", "failed"),
        ("3", None, "start", "done"),
        ("4", None, "start", "offsite"),
    ]
    for request_id, parent_id, kind, state in requests:
        row = {"id": request_id, "parent_id": parent_id, "kind": kind, "state": state}
        writer.write("requests", row)
    page = {"id": 1, "request_id": "3", "reasons_json": '["http_error"]'}
    writer.write("pages", page)
    writer.close()

    (found,) = list_runs(tmp_path)

    assert count_rows(found) == {"requests": 4, "pages": 1, "failures": 2, "items": 0}
