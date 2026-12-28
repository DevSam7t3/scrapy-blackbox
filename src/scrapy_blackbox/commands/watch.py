"""``scrapy blackbox replay --watch``: replay again each time the code is saved."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from scrapy.utils.conf import closest_scrapy_cfg

from scrapy_blackbox.commands.common import FINE
from scrapy_blackbox.commands.text import columns, one_line, printable, shorten
from scrapy_blackbox.replay.compare import Outcome

# Tells the command that it was started by a watching one. It then prints JSON for it.
STARTED_BY_WATCH = "SCRAPY_BLACKBOX_STARTED_BY_WATCH"

DEFAULT_LIMIT = 20

SECONDS_BETWEEN_CHECKS = 0.2

# Folders that never hold the code of the project.
SKIPPED_FOLDERS = frozenset(
    {"__pycache__", "build", "dist", "env", "node_modules", "site-packages", "venv"}
)

MAX_CHANGES = 5
MAX_URLS = 3
MAX_SELECTORS = 5

# The time of the last change and the size of each file.
Snapshot = dict[str, tuple[int, int]]


def watch() -> int:
    """Run until the user stops it."""
    watcher = _Watcher(_project_folder())
    print("Watching the Python files of the project. Stop with Ctrl-C.\n")
    try:
        while True:
            watcher.replay()
            watcher.wait_for_change()
    except KeyboardInterrupt:
        print("\nStopped.")
        return FINE


def _project_folder() -> Path:
    config = closest_scrapy_cfg()
    return Path(config).parent if config else Path.cwd()


class _Watcher:
    def __init__(self, folder: Path) -> None:
        self._folder = folder
        # Code of the project that lies in another folder.
        self._other_files: set[str] = set()
        self._seen: Snapshot = {}
        self._last: dict[str, Any] | None = None

    def replay(self) -> None:
        """Replay in a new process, and start again if a file changes meanwhile.

        Python cannot load changed modules again reliably, and a Twisted reactor
        cannot run twice.
        """
        while True:
            self._seen = self._snapshot()
            started_at = time.monotonic()
            # A file, because a full pipe would stop the other process.
            with tempfile.TemporaryFile("w+", encoding="utf-8") as output:
                process = subprocess.Popen(
                    self._command(),
                    stdout=output,
                    env=os.environ
                    | {
                        STARTED_BY_WATCH: "1",
                        # Compiled files are only as exact as one second, so a quick
                        # second change could go unnoticed.
                        "PYTHONDONTWRITEBYTECODE": "1",
                        "PYTHONIOENCODING": "utf-8",
                    },
                )
                try:
                    has_changed = self._wait_for_process(process)
                finally:
                    _stop(process)
                if has_changed:
                    continue
                output.seek(0)
                text = output.read()
            self._report(text, process.returncode, time.monotonic() - started_at)
            return

    def _command(self) -> list[str]:
        # Scrapy removes the name of the command from sys.argv.
        command = [sys.executable, *sys.orig_argv[1:]]
        if self._last is not None:
            # A crawl in the meantime must not change what is compared.
            command += ["--run", self._last["run"]]
        return command

    def _wait_for_process(self, process: subprocess.Popen[Any]) -> bool:
        """Return whether a file changed before the process ended."""
        while process.poll() is None:
            time.sleep(SECONDS_BETWEEN_CHECKS)
            if self._snapshot() != self._seen:
                self._wait_until_quiet()
                return True
        return False

    def wait_for_change(self) -> None:
        while self._snapshot() == self._seen:
            time.sleep(SECONDS_BETWEEN_CHECKS)
        self._wait_until_quiet()

    def _wait_until_quiet(self) -> None:
        """An editor or a tool can save several files one after another."""
        before = self._snapshot()
        while True:
            time.sleep(SECONDS_BETWEEN_CHECKS)
            now = self._snapshot()
            if now == before:
                return
            before = now

    def _snapshot(self) -> Snapshot:
        found: Snapshot = {}
        for path in (*python_files(self._folder), *self._other_files):
            try:
                status = os.stat(path)
            except OSError:
                # Deleted, or being replaced by an editor.
                continue
            found[path] = (status.st_mtime_ns, status.st_size)
        return found

    def _report(self, text: str, exit_code: int, seconds: float) -> None:
        clock = time.strftime("%H:%M:%S")
        try:
            data = json.loads(text)
        except ValueError:
            print(f"{clock}  The replay ended with code {exit_code}.")
            print(printable(text).rstrip(), flush=True)
            return
        if "error" in data:
            print(f"{clock}  {printable(data['error']).rstrip()}\n", flush=True)
            return
        self._other_files = set(data.pop("files"))
        print(f"{clock}  {summary(data)}  ({seconds:.1f} s)")
        lines = [*changes(self._last, data), *selectors(data)]
        print(printable("\n".join([*lines, ""])), flush=True)
        self._last = data


def _stop(process: subprocess.Popen[Any]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def python_files(folder: Path) -> Iterator[str]:
    for path, folders, files in os.walk(folder):
        folders[:] = [
            name
            for name in folders
            if name not in SKIPPED_FOLDERS
            and not name.startswith(".")
            and not os.path.exists(os.path.join(path, name, "pyvenv.cfg"))
        ]
        for name in files:
            if name.endswith(".py"):
                yield os.path.join(path, name)


def summary(data: dict[str, Any]) -> str:
    counts = [f"{n} {name}" for name, n in data["counts"].items() if n]
    text = f"{len(data['pages'])} pages: {', '.join(counts)}"
    failing = sum(page["still_fails"] for page in data["pages"])
    if not failing:
        return text
    return f"{text}. {failing} still {'fails' if failing == 1 else 'fail'}"


def changes(before: dict[str, Any] | None, now: dict[str, Any]) -> list[str]:
    """What is different from the last replay, or from the crawl at first."""
    if before is None:
        known = {page["request"]: (str(Outcome.SAME), "") for page in now["pages"]}
    else:
        known = {page["request"]: _result(page) for page in before["pages"]}
    groups: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for page in now["pages"]:
        if known.get(page["request"]) != (result := _result(page)):
            groups[(result[0], page["callback"], result[1])].append(page["url"])
    if not groups:
        return [] if before is None else ["  Nothing changed."]
    lines = []
    ordered = sorted(groups.items(), key=lambda group: -len(group[1]))
    for (outcome, callback, difference), urls in ordered[:MAX_CHANGES]:
        word = "page" if len(urls) == 1 else "pages"
        text = f"{callback}: {difference}" if difference else callback
        lines.append(one_line(f"now {outcome}: {len(urls)} {word}, {text}"))
        lines += [shorten(url, 200) for url in urls[:MAX_URLS]]
        if len(urls) > MAX_URLS:
            lines.append(f"... and {len(urls) - MAX_URLS} more")
    if len(ordered) > MAX_CHANGES:
        lines.append(f"... and {len(ordered) - MAX_CHANGES} more kinds of change")
    return _indented(lines)


def _result(page: dict[str, Any]) -> tuple[str, str]:
    return page["outcome"], page["difference"]


def selectors(data: dict[str, Any]) -> list[str]:
    rows = [
        [
            f"{_short_path(selector['file'])}:{selector['line']}",
            shorten(selector["selector"]),
            selector["where"],
        ]
        for selector in data["empty_selectors"]
        if selector["is_suspicious"]
    ]
    if not rows:
        return []
    hidden = len(rows) - MAX_SELECTORS
    more = [f"    ... and {hidden} more"] if hidden > 0 else []
    return ["  matched nothing:", columns(rows[:MAX_SELECTORS], "    "), *more]


def _short_path(file: str) -> str:
    path, folder = Path(file), Path.cwd()
    return str(path.relative_to(folder) if path.is_relative_to(folder) else path)


def _indented(lines: Iterable[str]) -> list[str]:
    return [("  " if line.startswith("now ") else "    ") + line for line in lines]
