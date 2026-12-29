from __future__ import annotations

from pathlib import Path

import pytest

from scrapy_blackbox.store.accepted import (
    ACCEPTED_FILE,
    Accepted,
    read_accepted,
    write_accepted,
)


def test_the_accepted_runs_are_remembered(tmp_path: Path) -> None:
    assert read_accepted(tmp_path) == Accepted()

    write_accepted(tmp_path, "2026", "books")
    write_accepted(tmp_path, "2028", "films")
    write_accepted(tmp_path, "2027", "books")

    accepted = read_accepted(tmp_path)
    assert (accepted.run, accepted.newest) == ("2028", "2028")
    kinds = [accepted.run_for(kind) for kind in ("books", "films", "other")]
    assert kinds == ["2027", "2028", ""]
    assert [path.name for path in tmp_path.iterdir()] == [ACCEPTED_FILE]


def test_going_back_only_undoes_the_same_kind(tmp_path: Path) -> None:
    write_accepted(tmp_path, "2028", "films")
    write_accepted(tmp_path, "2026", "books")
    assert read_accepted(tmp_path).run == "2028"

    write_accepted(tmp_path, "2025", "films")
    assert read_accepted(tmp_path).run == "2026"


def test_the_file_of_an_older_version_is_for_all_crawls(tmp_path: Path) -> None:
    (tmp_path / ACCEPTED_FILE).write_text('{"run": "2026"}')

    assert read_accepted(tmp_path).run_for("books") == "2026"


@pytest.mark.parametrize(
    "text", ["", "[]", '{"run": 5}', '{"run": "1", "kinds": []}', '{"kinds": {}}']
)
def test_a_damaged_file_is_an_error(tmp_path: Path, text: str) -> None:
    (tmp_path / ACCEPTED_FILE).write_text(text)

    with pytest.raises(ValueError):  # noqa: PT011
        read_accepted(tmp_path)
    write_accepted(tmp_path, "2026", "books")
    assert read_accepted(tmp_path).run == "2026"


def test_a_damaged_kind_is_an_error(tmp_path: Path) -> None:
    (tmp_path / ACCEPTED_FILE).write_text('{"run": "1", "kinds": {"books": 5}}')

    with pytest.raises(ValueError, match="wrong form"):
        read_accepted(tmp_path)
