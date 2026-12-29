from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from scrapy.exceptions import UsageError

from scrapy_blackbox.store.runs import RunInUseError
from tests.commands import execute
from tests.unit.test_runs import write_run

FINISHED: dict[str, Any] = {
    "finished_at": "2026-12-27T10:01:05+00:00",
    "finish_reason": "finished",
}


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """Three ended runs of one spider, an active one, and one of another."""
    started_at = "2026-12-27T10:00:00+00:00"
    good = {"good_callbacks_json": '["parse"]'}
    runs: dict[str, dict[str, Any]] = {
        "shop/1": FINISHED | good,
        "shop/2": FINISHED,
        "shop/3": FINISHED | {"limit_step": 1},
        "shop/4": {},
        "news/1": FINISHED | {"spider": "news"},
    }
    for name, row in runs.items():
        write_run(tmp_path / f"{name}.db", started_at=started_at, **row)
    return tmp_path


def files(folder: Path) -> list[str]:
    paths = (path.relative_to(folder) for path in folder.rglob("*.db"))
    return sorted(str(path.with_suffix("")) for path in paths)


def test_runs_prints_a_table(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert execute(folder, "runs", "shop") == 0

    header, *lines = capsys.readouterr().out.splitlines()
    assert header.split()[:4] == ["SPIDER", "RUN", "STATUS", "TIME"]
    assert [line.split()[:3] for line in lines] == [
        ["shop", "4", "running"],
        ["shop", "3", "finished"],
        ["shop", "2", "finished"],
        ["shop", "1", "finished"],
    ]
    assert lines[1].endswith("size limit reached")
    assert lines[3].endswith("protected")
    assert "0:01:05" in lines[1]


def test_text_in_a_recording_cannot_control_the_terminal(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_run(folder / "shop/6.db", **FINISHED | {"finish_reason": "a\x1b]0;b\x07\nc"})

    execute(folder, "runs", "shop")

    output = capsys.readouterr().out
    assert "\x1b" not in output
    assert len(output.splitlines()) == 6


def test_runs_prints_json(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    execute(folder, "runs", "--json")

    rows = json.loads(capsys.readouterr().out)
    assert [(row["spider"], row["run"]) for row in rows][:2] == [
        ("news", "1"),
        ("shop", "4"),
    ]
    assert rows[2]["limit"] == "good_bodies"
    assert rows[4]["protected"] is True
    assert rows[0]["pages"] == 0


def test_clean_only_deletes_with_yes(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = files(folder)

    assert execute(folder, "clean", BLACKBOX_KEEP_RUNS=1) == 0
    assert "2.db" in capsys.readouterr().out
    assert files(folder) == before

    execute(folder, "clean", "--yes", BLACKBOX_KEEP_RUNS=1)
    output = capsys.readouterr().out
    assert "Deleted 1 runs of shop" in output
    assert "Left alone, because they are running: 1" in output
    assert files(folder) == ["news/1", "shop/1", "shop/3", "shop/4"]


def test_clean_all_also_deletes_protected_runs_but_not_active_ones(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    execute(folder, "clean", "shop", "--all")
    assert len(files(folder)) == 5
    assert capsys.readouterr().out.count("(protected)") == 1

    execute(folder, "clean", "shop", "--all", "--yes")
    assert files(folder) == ["news/1", "shop/4"]


def test_clean_uses_the_number_of_runs_that_the_spider_keeps(folder: Path) -> None:
    settings_json = '{"BLACKBOX_KEEP_RUNS": 100}'
    write_run(folder / "shop/5.db", settings_json=settings_json, **FINISHED)

    execute(folder, "clean", "shop", "--yes", BLACKBOX_KEEP_RUNS=1)
    assert len(files(folder)) == 6

    execute(folder, "clean", "shop", "--yes", command_line={"BLACKBOX_KEEP_RUNS": 1})
    assert files(folder) == ["news/1", "shop/1", "shop/4", "shop/5"]


@pytest.mark.parametrize(
    "settings_json",
    ["{bad", "[1]", '{"BLACKBOX_KEEP_RUNS": 0}', '{"BLACKBOX_KEEP_RUNS": 1}'],
)
def test_clean_never_keeps_fewer_runs_than_the_project_asks_for(
    folder: Path, settings_json: str
) -> None:
    write_run(folder / "shop/5.db", settings_json=settings_json, **FINISHED)
    before = files(folder)

    execute(folder, "clean", "shop", "--yes", BLACKBOX_KEEP_RUNS=100)

    assert files(folder) == before


def test_clean_reports_what_it_cannot_delete(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(run: Any) -> None:
        raise RunInUseError("somebody reads it")

    monkeypatch.setattr("scrapy_blackbox.commands.clean.delete_run", fail)

    assert execute(folder, "clean", "news", "--all", "--yes", "--json") == 2
    (row,) = json.loads(capsys.readouterr().out)
    assert row["result"] == "NOT deleted"
    assert row["error"] == "somebody reads it"


def test_the_dir_option_wins_over_the_setting(folder: Path) -> None:
    assert execute(Path("nowhere"), "runs", "--dir", str(folder)) == 0


@pytest.mark.parametrize("arguments", [["runs"], ["clean"], ["runs", "unknown"]])
def test_nothing_found_is_an_error(
    tmp_path: Path, arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert execute(tmp_path, *arguments) == 2
    assert "No recordings" in capsys.readouterr().out
    assert execute(tmp_path, *arguments, "--json") == 2
    assert "No recordings" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize(
    "arguments", [[], ["unknown"], ["runs", "a", "b"], ["why"], ["show", "a", "b", "c"]]
)
def test_wrong_usage(folder: Path, arguments: list[str]) -> None:
    with pytest.raises(UsageError):
        execute(folder, *arguments)


def test_an_invalid_setting_is_explained(folder: Path) -> None:
    with pytest.raises(UsageError, match="BLACKBOX_KEEP_RUNS must be"):
        execute(folder, "runs", BLACKBOX_KEEP_RUNS=0)


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        (["clean", "shop", "--run", "2026", "--all", "--yes"], "--run"),
        (["runs", "--run", "2026"], "--run"),
        (["repaly", "shop"], "There is no command repaly"),
        (["replay"], "Name the spider"),
        (["slow", "shop", "extra"], "extra"),
    ],
)
def test_a_wrong_command_says_what_is_wrong(
    tmp_path: Path, arguments: list[str], text: str
) -> None:
    with pytest.raises(UsageError, match=text) as error:
        execute(tmp_path, *arguments)

    assert not error.value.print_help


def test_a_misspelt_spider_names_the_others(tmp_path: Path, capsys: Any) -> None:
    (tmp_path / "shop").mkdir()
    recording = Path(__file__).parent.parent / "old_recordings" / "0.4.0a1.db"
    shutil.copy(recording, tmp_path / "shop")

    assert execute(tmp_path, "slow", "shpo") == 2
    text = capsys.readouterr().out
    assert "No recordings of shpo" in text
    assert "It has: shop" in text
