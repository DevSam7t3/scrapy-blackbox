from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from scrapy_blackbox.store import writer as writer_module
from scrapy_blackbox.store.runs import (
    SECONDS_TO_TRUST_PROCESS,
    SECONDS_UNTIL_CRASHED,
    SECONDS_UNTIL_CRASHED_ELSEWHERE,
    Run,
    Status,
    clean_folder,
    count_rows,
    delete_run,
    folder_name,
    list_runs,
    runs_to_delete,
)
from scrapy_blackbox.store.writer import RunWriter


def run(number: int, callback: str | None, status: Status = Status.FINISHED) -> Run:
    callbacks = frozenset({callback} if callback else ())
    return Run(Path(f"{number}.db"), status, 0, good_callbacks=callbacks)


def test_only_old_runs_that_have_ended_are_deleted() -> None:
    newest_first = [
        run(7, None, status=Status.RUNNING),
        run(6, None),
        run(5, None, status=Status.CRASHED),
        run(4, None, status=Status.UNREADABLE),
        run(3, None, status=Status.RUNNING),
        run(2, "parse"),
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


def test_different_spiders_have_different_folders() -> None:
    names = ["a_com", "a.com", "a com", "A_com", "a/com", "ä.com"]
    folders = {folder_name(name).lower() for name in names}

    assert len(folders) == len(names)
    assert folder_name("shop-2_new") == "shop-2_new"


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
        # The clock of another computer can be wrong.
        ({"hostname": "elsewhere"}, SECONDS_UNTIL_CRASHED + 1, "running"),
        ({"hostname": "elsewhere"}, SECONDS_UNTIL_CRASHED_ELSEWHERE + 1, "crashed"),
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


def test_a_run_that_is_still_open_is_never_deleted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Such as the run of a computer that slept over the weekend."""
    path = tmp_path / "1.db"
    writer = RunWriter(path, 10**6)
    writer.write("run", {"run_id": "1", "hostname": platform.node(), "pid": 1})
    wait_until(lambda: list_runs(tmp_path)[0].status is not Status.UNREADABLE)
    set_age(path, 10 * SECONDS_TO_TRUST_PROCESS)
    (found,) = list_runs(tmp_path)
    assert found.status is Status.CRASHED

    clean_folder(tmp_path, keep=0)

    assert "is in use" in caplog.text
    writer.write("requests", {"id": "1"})
    assert writer.close()
    delete_run(found)
    assert list(tmp_path.iterdir()) == []


def test_a_run_that_is_gone_already_is_no_error(tmp_path: Path) -> None:
    write_run(tmp_path / "1.db", finished_at="2026-12-27")
    (found,) = list_runs(tmp_path)

    delete_run(found)
    delete_run(found)

    assert list(tmp_path.iterdir()) == []


def test_a_new_run_is_visible_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(writer_module, "SECONDS_PER_COMMIT", 60)
    writer = RunWriter(tmp_path / "1.db", 10**6)
    writer.write("run", {"run_id": "1"})

    wait_until(lambda: list_runs(tmp_path)[0].status is Status.RUNNING)
    writer.close()


def test_a_recording_that_disappears_is_noticed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    writer = RunWriter(tmp_path / "1.db", 10**6)
    writer.write("run", {"run_id": "1"})
    wait_until(lambda: list_runs(tmp_path)[0].status is not Status.UNREADABLE)
    for path in tmp_path.iterdir():
        path.unlink()

    assert not writer.close()
    assert "was deleted during the run" in caplog.text


def test_one_file_that_cannot_be_deleted_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    original = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "2.db":
            raise PermissionError
        original(self, missing_ok)

    for number in range(4):
        write_run(tmp_path / f"{number}.db", finished_at="2026-12-27")
    monkeypatch.setattr(Path, "unlink", unlink)

    clean_folder(tmp_path, keep=0)

    assert [path.name for path in tmp_path.iterdir()] == ["2.db"]
    assert "Cannot delete the old recording" in caplog.text


@pytest.mark.parametrize(
    "row",
    [
        {"pid": None},
        {"good_callbacks_json": "5"},
        {"limit_step": 9},
        {"started_at": "soon", "finished_at": "later"},
    ],
)
def test_a_damaged_run_does_not_hide_the_others(
    tmp_path: Path, row: dict[str, Any]
) -> None:
    write_run(tmp_path / "1.db", **row)
    set_age(tmp_path / "1.db", SECONDS_UNTIL_CRASHED + 1)
    write_run(tmp_path / "2.db", finished_at="2026-12-27")

    statuses = [found.status for found in list_runs(tmp_path)]

    assert statuses == [Status.FINISHED, Status.UNREADABLE]


def test_an_active_run_shows_signs_of_life(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(writer_module, "SECONDS_BETWEEN_SIGNS_OF_LIFE", 0.05)
    path = tmp_path / "1.db"
    writer = RunWriter(path, 10**6)

    # While it waits for something to write:
    set_age(path, 1000)
    wait_until(lambda: time.time() - path.stat().st_mtime < 10)

    # While it always has something to write:
    monkeypatch.setattr(RunWriter, "_wait_for_entry", lambda self: self._queue.get())
    writer.write("requests", {"id": "0"})
    time.sleep(0.1)
    set_age(path, 1000)
    writer.write("run", {"run_id": "1"})
    wait_until(lambda: time.time() - path.stat().st_mtime < 10)
    writer.close()


def wait_until(is_done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not is_done():
        assert time.monotonic() < deadline
        time.sleep(0.02)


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
