from __future__ import annotations

import logging
import math
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from scrapy_blackbox.pages import PackedBody, RaisedError
from scrapy_blackbox.store import writer as writer_module
from scrapy_blackbox.store.reader import RecordingError, load_pages
from scrapy_blackbox.store.schema import SCHEMA_VERSION
from scrapy_blackbox.store.writer import RunWriter
from tests.recordings import PAGE, query, write_pages

MEGABYTE = 1024 * 1024


def test_pages_survive_a_round_trip_in_order(tmp_path: Path) -> None:
    path = tmp_path / "new-folder" / "run.db"
    failed = replace(PAGE, error=RaisedError("ValueError"), items=[], request_id="2")
    failed = replace(failed, replay_problem="a lambda")

    write_pages(path, [PAGE, failed])

    pages = load_pages(path)
    bodies = [page.body.unpack() for page in pages if isinstance(page.body, PackedBody)]
    assert bodies == [PAGE.body, PAGE.body]
    assert [replace(page, body=b"") for page in pages] == [
        replace(page, body=b"") for page in (PAGE, failed)
    ]


def test_equal_bodies_are_stored_once(tmp_path: Path) -> None:
    path = tmp_path / "run.db"

    write_pages(path, [PAGE, PAGE, replace(PAGE, body=b"other")])

    assert len(query(path, "SELECT * FROM bodies")) == 2
    assert len(load_pages(path)) == 3


def test_a_recording_can_be_read_while_it_is_written(tmp_path: Path) -> None:
    writer = RunWriter(tmp_path / "run.db", MEGABYTE)
    writer.write("run", {"run_id": "a"})
    committed = threading.Event()

    for _ in range(50):
        if query(tmp_path / "run.db", "SELECT * FROM run"):
            committed.set()
            break
        committed.wait(0.1)
    writer.close()

    assert committed.is_set()


def test_more_rows_than_fit_in_one_commit_are_all_saved(tmp_path: Path) -> None:
    path = tmp_path / "run.db"
    count = 2 * writer_module.ROWS_PER_COMMIT + 1
    writer = RunWriter(path, 100 * MEGABYTE)
    for number in range(count):
        assert writer.write("requests", {"id": str(number)})
    writer.close()

    assert query(path, "SELECT COUNT(*) AS n FROM requests") == [{"n": count}]


def test_bodies_of_failed_pages_have_more_room(tmp_path: Path) -> None:
    writer = RunWriter(tmp_path / "run.db", max_queued_bytes=1_000)

    assert not writer.write_body({"id": 1}, b"a" * 900)
    assert writer.write_body({"id": 1}, b"a" * 900, has_failed=True)
    assert writer.close()


def test_a_full_queue_refuses_bodies_first_and_then_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    may_write = threading.Event()
    original = RunWriter._write_batch

    def slow_write(self: RunWriter, batch: list[writer_module._Entry]) -> None:
        may_write.wait(10)
        original(self, batch)

    monkeypatch.setattr(RunWriter, "_write_batch", slow_write)
    writer = RunWriter(tmp_path / "run.db", max_queued_bytes=10_000)

    assert writer.write_body({"id": 1}, b"a" * 9_000)
    assert not writer.write_body({"id": 2}, b"a" * 9_000)
    assert writer.write("run", {"run_id": "a", "project": "a" * 9_000})
    row = {"run_id": "b", "project": "a" * 9_000}
    assert not writer.write("run", row)
    assert writer.write("run", row, is_essential=True)

    may_write.set()
    writer.close()
    assert writer.queued_bytes == 0


def test_a_failing_disk_is_logged_once_and_rows_are_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(*args: object) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(writer_module, "insert_statement", fail)
    writer = RunWriter(tmp_path / "run.db", MEGABYTE)
    with caplog.at_level(logging.ERROR):
        accepted = sum(writer.write("run", {"run_id": str(n)}) for n in range(1000))
        writer.close()

    assert writer.lost_rows == accepted
    assert not writer.write("run", {"run_id": "late"})
    assert len(caplog.records) == 1


def test_a_bad_value_loses_only_its_own_row(tmp_path: Path) -> None:
    path = tmp_path / "run.db"
    writer = RunWriter(path, MEGABYTE)
    writer.write("requests", {"id": "1", "note": "cut emoji \ud83d"})
    writer.write("requests", {"id": "2", "priority": 2**70, "latency": math.nan})
    writer.write("requests", {"id": "3", "note": object()})
    writer.write("requests", {"id": "4", "note": "ü"})

    assert not writer.close()
    rows = query(path, "SELECT id, note, latency FROM requests ORDER BY id")
    assert [(row["id"], row["note"]) for row in rows] == [
        ("1", "cut emoji \\ud83d"),
        ("2", None),
        ("4", "ü"),
    ]
    assert rows[1]["latency"] is None
    assert writer.lost_rows == 1


def test_a_writer_that_is_too_slow_is_not_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    may_write = threading.Event()
    monkeypatch.setattr(RunWriter, "_write_batch", lambda *_: may_write.wait(10))
    monkeypatch.setattr(writer_module, "SECONDS_TO_FINISH", 0.1)
    monkeypatch.setattr(writer_module, "SECONDS_PER_COMMIT", 0)
    writer = RunWriter(tmp_path / "run.db", MEGABYTE)
    for number in range(5):
        writer.write("run", {"run_id": str(number)})

    assert not writer.close()
    assert writer.lost_rows > 0
    assert "is not complete" in caplog.text
    may_write.set()


def test_a_closed_recording_is_one_file(tmp_path: Path) -> None:
    write_pages(tmp_path / "run.db", [PAGE])

    assert [path.name for path in tmp_path.iterdir()] == ["run.db"]


def test_a_recording_that_cannot_start_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(writer_module, "create_script", lambda: "not SQL")

    with pytest.raises(sqlite3.OperationalError):
        RunWriter(tmp_path / "run.db", MEGABYTE)
    assert list(tmp_path.iterdir()) == []


def test_loading_a_missing_file_does_not_create_it(tmp_path: Path) -> None:
    path = tmp_path / "missing.db"

    with pytest.raises(RecordingError):
        load_pages(path)
    assert not path.exists()


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE pages SET status = 'x'",
        "UPDATE pages SET response_class = 'os.system'",
        "UPDATE pages SET input_meta_json = '[]'",
        "UPDATE items SET data_json = '5'",
        f"PRAGMA user_version = {SCHEMA_VERSION + 1}",
    ],
)
def test_a_recording_that_cannot_be_read_names_the_file(
    tmp_path: Path, damage: str
) -> None:
    path = tmp_path / "run.db"
    write_pages(path, [PAGE])
    with sqlite3.connect(path) as connection:
        connection.execute(damage)

    with pytest.raises(RecordingError, match=r"run\.db"):
        load_pages(path)


def test_only_the_owner_can_read_a_recording(tmp_path: Path) -> None:
    path = tmp_path / "run.db"
    write_pages(path, [])

    assert path.stat().st_mode & 0o777 == 0o600
