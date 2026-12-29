"""The commands must work with the recordings of every earlier version.

``tests/old_recordings`` has the same small crawl, recorded by each release. See
``make.py`` there to add one.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from scrapy import Request, Spider
from scrapy.http import Response, TextResponse

from scrapy_blackbox.replay.compare import Outcome
from tests.commands import execute
from tests.integration.conftest import Replay
from tests.old_recordings import make

RECORDINGS = sorted((Path(__file__).parent.parent / "old_recordings").glob("*.db"))

SITE = "http://shop.example"


class ShopSpider(Spider):
    """The spider of the recordings, but with a repaired selector for the price."""

    name = "shop"

    async def start(self) -> AsyncIterator[Any]:
        yield Request(f"{SITE}/list")

    def parse(self, response: Response) -> Iterator[Any]:
        assert isinstance(response, TextResponse)
        yield from response.follow_all(css="a", callback=self.parse_product)
        yield response.follow("/gone", self.parse_product)

    async def parse_product(self, response: Response) -> AsyncIterator[Any]:
        if response.url.endswith("3"):
            raise ValueError("unexpected page")
        assert self.crawler.engine is not None
        stock = await self.crawler.engine.download_async(Request(f"{SITE}/stock"))
        yield {
            "name": response.css("h1::text").get(),
            "price": response.css(".price::text, .cost::text").get(),
            "stock": stock.css("b::text").get(),
        }


@pytest.fixture(params=RECORDINGS, ids=lambda path: path.stem)
def recording(request: pytest.FixtureRequest) -> Path:
    path: Path = request.param
    return path


def test_there_are_recordings() -> None:
    assert len(RECORDINGS) >= 7


@pytest.mark.parametrize(
    ("arguments", "exit_code", "text"),
    [
        (["runs", "shop"], 0, "finished"),
        (["why", "shop", f"{SITE}/p/1"], 0, "everything worked"),
        (["why", "shop", f"{SITE}/p/2"], 1, '"price" is empty'),
        (["why", "shop", f"{SITE}/p/3"], 1, "ValueError: unexpected page"),
        (["why", "shop", f"{SITE}/gone"], 1, "404"),
        (["diff", "shop", "--field", "price"], 1, "div.product > p.cost"),
        (["slow", "shop"], 0, "Time of one request"),
        (["show", "shop", f"{SITE}/p/1", "--json"], 0, "Relay 1"),
    ],
)
def test_the_commands(
    recording: Path,
    tmp_path: Path,
    capsys: Any,
    arguments: list[str],
    exit_code: int,
    text: str,
) -> None:
    assert execute(tmp_path, *arguments, "--file", str(recording)) == exit_code
    assert text in capsys.readouterr().out


def test_an_export_and_a_report(recording: Path, tmp_path: Path, capsys: Any) -> None:
    export, report = tmp_path / "export.db", tmp_path / "report.html"
    failed = ["shop", "--failed", "--file", str(recording)]
    exported = ["shop", "--file", str(export)]

    assert execute(tmp_path, "export", *failed, "-o", str(export)) == 0
    assert execute(tmp_path, "report", *exported, "-o", str(report)) == 0
    capsys.readouterr()
    assert execute(tmp_path, "why", *exported, f"{SITE}/p/2", "--json") == 1

    assert json.loads(capsys.readouterr().out)["answer"] == "missing_field"
    assert report.stat().st_size > 10_000


def test_a_replay(recording: Path, replay_offline: Replay) -> None:
    outcomes = {
        page.page.url.rpartition("/")[2]: page.outcome
        for page in replay_offline(ShopSpider, recording)
    }

    assert outcomes["1"] is Outcome.SAME
    assert outcomes["2"] is Outcome.FIXED
    assert outcomes["3"] is Outcome.SAME


def test_a_folder_with_runs_of_all_versions(tmp_path: Path, capsys: Any) -> None:
    folder = tmp_path / "shop"
    folder.mkdir()
    for number, path in enumerate(RECORDINGS):
        shutil.copy(path, folder / f"2020010{number + 1}-000000-aaaaaa.db")
    capsys.readouterr()

    assert execute(tmp_path, "runs", "--json") == 0
    runs = json.loads(capsys.readouterr().out)
    assert {run["failures"] for run in runs} == {3}
    assert len(runs) == len(RECORDINGS)
    assert execute(tmp_path, "accept", "shop") == 0
    # The newest one is also the last with good pages.
    assert execute(tmp_path, "clean", "shop", "--yes", BLACKBOX_KEEP_RUNS=2) == 0
    assert len(list(folder.glob("*.db"))) == 2


def test_the_script_still_makes_one(tmp_path: Path) -> None:
    script = Path(make.__file__)
    copy = tmp_path / "make.py"
    copy.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")

    environment = os.environ | {"PYTHONPATH": str(script.parents[2] / "src")}
    subprocess.run(
        [sys.executable, str(copy), "new"], check=True, timeout=60, env=environment
    )

    data = (tmp_path / "new.db").read_bytes()
    assert str(tmp_path).encode() not in data
    assert platform.node().encode() not in data
    assert b"secret" not in data
