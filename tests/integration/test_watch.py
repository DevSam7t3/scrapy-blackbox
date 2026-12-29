"""``scrapy blackbox replay --watch``"""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from scrapy_blackbox.commands import watch
from scrapy_blackbox.commands.watch import changes, python_files, summary
from tests.conftest import Crawl
from tests.integration import parsing
from tests.integration.conftest import recorder_settings
from tests.integration.test_replay_command import REQUIRED, SETTINGS, SPIDER

BROKEN = SPIDER.replace(".price::text", ".gone::text")


def page(number: int, outcome: str, difference: str = "") -> dict[str, Any]:
    return {
        "request": str(number),
        "url": f"http://shop.example/{number}",
        "callback": "parse",
        "outcome": outcome,
        "difference": difference,
        "still_fails": False,
    }


def report(*pages: dict[str, Any]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for each in pages:
        counts[each["outcome"]] = counts.get(each["outcome"], 0) + 1
    return {"pages": list(pages), "counts": counts, "empty_selectors": []}


def test_only_changes_since_the_last_replay_are_shown() -> None:
    first = report(page(1, "same"), page(2, "broken", "a"), page(3, "broken", "a"))
    second = report(page(1, "same"), page(2, "fixed"), page(3, "broken", "a"))

    assert summary(first) == "3 pages: 1 same, 2 broken"
    assert changes(None, first)[0] == "  now broken: 2 pages, parse: a"
    assert changes(first, second) == [
        "  now fixed: 1 page, parse",
        "    http://shop.example/2",
    ]
    assert changes(second, second) == ["  Nothing changed."]


def test_only_files_of_the_project_are_watched(tmp_path: Path) -> None:
    for name in (
        "shop/spiders/a.py",
        "shop/notes.txt",
        ".git/b.py",
        "node_modules/c.py",
        "my-python/pyvenv.cfg",
        "my-python/lib/d.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    assert list(python_files(tmp_path)) == [str(tmp_path / "shop/spiders/a.py")]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_a_signal_is_not_lost_while_python_deletes_an_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[int] = []
    monkeypatch.setattr(watch, "_received", received)

    class Interrupted:
        def __del__(self) -> None:
            watch._stop_now(signal.SIGINT)

    # Python ignores the exception here.
    Interrupted()
    assert received == [signal.SIGINT]

    with pytest.raises(KeyboardInterrupt):
        watch._pause()


class Watching:
    """A running command whose output can be read line by line."""

    def __init__(self, project: Path, recordings: Path) -> None:
        self.spider = project / "shop.py"
        source = Path(__file__).parents[2] / "src"
        command = ["blackbox", "replay", "site", "--watch", "--dir", str(recordings)]
        self.process = subprocess.Popen(
            [sys.executable, "-m", "scrapy", *command],
            cwd=project,
            env={"PYTHONPATH": str(source), "PATH": "", "PYTHONUNBUFFERED": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        self._lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)

    def wait_until_callback_runs(self) -> None:
        started = self.spider.with_name("started")
        deadline = time.monotonic() + 30
        while not started.exists():
            assert time.monotonic() < deadline
            time.sleep(0.1)

    def wait_for(self, text: str) -> str:
        """The output until this text."""
        output = ""
        deadline = time.monotonic() + 40
        while text not in output:
            try:
                output += self._lines.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise AssertionError(f"{text!r} is not in {output!r}") from None
        return output


@pytest.fixture
def watching(crawl: Crawl, tmp_path: Path) -> Iterator[Watching]:
    recordings = tmp_path / "recordings"
    crawl(parsing.CatalogSpider, recorder_settings(recordings) | REQUIRED)
    project = tmp_path / "project"
    project.mkdir()
    (project / "scrapy.cfg").write_text("[settings]\ndefault = shop_settings\n")
    (project / "shop_settings.py").write_text(SETTINGS)
    (project / "shop.py").write_text(BROKEN)
    command = Watching(project, recordings)
    yield command
    if command.process.poll() is None:
        command.process.kill()
    command.process.wait()


NOISY = """
import atexit, os, subprocess
atexit.register(print, "the end")
os.write(1, b"\\xff\\xfe5")
subprocess.run(["/bin/echo", "from another program"])
"""

WRITES_CODE = """
import pathlib, time
pathlib.Path(__file__).with_name("made.py").write_text(f"made_at = {time.time()}")
"""

HANGS = SPIDER.replace(
    'yield {"number"',
    'open("started", "w").close(); import time; time.sleep(60); yield {"number"',
)


def test_what_a_project_does_cannot_disturb_the_watching(watching: Watching) -> None:
    watching.wait_for("shop.py:")

    # A slow callback is stopped at once when the file is saved again.
    watching.spider.write_text(HANGS)
    watching.wait_until_callback_runs()
    saved_at = time.monotonic()
    watching.spider.write_text(SPIDER + NOISY)
    assert "6 pages: 5 same, 1 fixed" in watching.wait_for("now fixed: 1 page")
    assert time.monotonic() - saved_at < 5

    watching.spider.write_text(SPIDER + WRITES_CODE)
    assert "made.py changed again" in watching.wait_for("Save a file to replay again")


def test_a_replay_ends_with_the_watching_command(watching: Watching) -> None:
    watching.wait_for("shop.py:")
    watching.spider.write_text(HANGS)
    watching.wait_until_callback_runs()
    children = subprocess.run(
        ["/usr/bin/pgrep", "-P", str(watching.process.pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    watching.process.kill()

    assert len(children) == 1
    deadline = time.monotonic() + 10
    while _is_running(int(children[0])) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _is_running(int(children[0]))


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_saving_a_fix_refreshes_the_result(watching: Watching) -> None:
    first = watching.wait_for("shop.py:")
    assert "now broken: 2 pages, parse_product" in first

    # A mistake does not stop it.
    watching.spider.write_text(BROKEN + "\ndef")
    mistake = watching.wait_for("SyntaxError")
    assert "The spiders cannot be loaded" in mistake
    assert "<frozen" not in mistake

    watching.spider.write_text(SPIDER)
    fixed = watching.wait_for("now fixed: 1 page")
    assert "6 pages: 5 same, 1 fixed" in fixed

    # The tests can run in the background, where a shell turns Ctrl-C off.
    if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
        watching.process.send_signal(signal.SIGINT)
        assert "Stopped." in watching.wait_for("Stopped.")
        assert watching.process.wait(10) == 0


@pytest.mark.parametrize(
    ("received", "exit_code"), [([signal.SIGINT], 0), ([signal.SIGTERM], 1)]
)
def test_a_signal_while_the_temporary_folder_is_deleted(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, received: list[int], exit_code: int
) -> None:
    def replay(watcher: Any) -> None:
        # What ``shutil.rmtree`` makes of an interruption
        watch._received.extend(received)
        raise OSError("Bad file descriptor")

    monkeypatch.setattr(watch, "_received", [])
    monkeypatch.setattr(watch, "_listen_for_signals", lambda: None)
    monkeypatch.setattr(watch._Watcher, "replay", replay)

    assert watch.watch() == exit_code
    assert ("Stopped." in capsys.readouterr().out) == (exit_code == 0)


def test_a_real_error_while_watching_is_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    def replay(watcher: Any) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr(watch, "_received", [])
    monkeypatch.setattr(watch, "_listen_for_signals", lambda: None)
    monkeypatch.setattr(watch._Watcher, "replay", replay)

    with pytest.raises(OSError, match="disk is full"):
        watch.watch()
