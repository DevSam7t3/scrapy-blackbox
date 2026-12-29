"""``scrapy blackbox replay --watch``: replay again each time the code is saved."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from scrapy.utils.conf import closest_scrapy_cfg

from scrapy_blackbox.commands.common import FINE
from scrapy_blackbox.replay.compare import Outcome
from scrapy_blackbox.source_code import is_library_file
from scrapy_blackbox.text import columns, one_line, printable, shorten

# Tells the command that a watching one started it, and where to write its result. Not
# to the standard output, because the spider can use that too.
RESULT_FILE = "SCRAPY_BLACKBOX_RESULT_FILE"

DEFAULT_LIMIT = 20

SECONDS_BETWEEN_CHECKS = 0.2

# In a very large project, looking at all files takes at most this share of the time.
MAX_SHARE_OF_TIME = 0.1

# Folders that never hold the code of the project.
SKIPPED_FOLDERS = frozenset({"__pycache__", "node_modules", "site-packages"})

# How often a replay starts again because a file changed meanwhile. After that, it runs
# to its end, because the project itself could write the file each time.
MAX_RESTARTS = 2

# A replay has nothing to save, so it does not get much time to stop.
SECONDS_TO_STOP = 0.5

MAX_CHANGES = 5
MAX_URLS = 3
MAX_SELECTORS = 5

# The time of the last change and the size of each file.
Snapshot = dict[str, tuple[int, int]]


def watch() -> int:
    """Run until the user stops it."""
    watcher = _Watcher(_project_folder())
    _listen_for_signals()
    print("Watching the Python files of the project. Stop with Ctrl-C.\n", flush=True)
    try:
        while True:
            watcher.replay()
            watcher.wait_for_change()
    except KeyboardInterrupt:
        pass
    except OSError:
        # Python can turn the interruption into this error, if it comes while the
        # temporary folder is deleted.
        if not _received:
            raise
        if _received[0] != signal.SIGINT:
            return 1
    print("\nStopped.")
    return FINE


# The signal that asked this process to stop, if there was one.
_received: list[int] = []


def _listen_for_signals() -> None:
    """Stop on Ctrl-C, a closed terminal or "kill", and end the replay as well."""
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        # A shell ignores Ctrl-C for commands in the background.
        if number is not None and signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, _stop_now)


def _stop_now(number: int, _: object = None) -> None:
    _received.append(number)
    if number == signal.SIGINT:
        raise KeyboardInterrupt
    sys.exit(1)


def _pause(seconds: float = SECONDS_BETWEEN_CHECKS) -> None:
    if _received:
        # Python drops an exception that is raised while it deletes an object.
        _stop_now(_received[0])
    time.sleep(seconds)


def _project_folder() -> Path:
    config = closest_scrapy_cfg()
    return Path(config).parent if config else Path.cwd()


class _Watcher:
    def __init__(self, folder: Path) -> None:
        self._folder = folder
        # Code of the project that lies in another folder.
        self._other_files: set[str] = set()
        self._seen: Snapshot = {}
        # How long the last look at all files took.
        self._check_seconds = 0.0
        self._last: dict[str, Any] | None = None

    def replay(self) -> None:
        """Replay in a new process, and start again if a file changes meanwhile.

        Python cannot load changed modules again reliably, and a Twisted reactor
        cannot run twice.
        """
        restarts = 0
        with tempfile.TemporaryDirectory(prefix="scrapy-blackbox-") as folder:
            while True:
                self._seen = self._snapshot()
                started_at = time.monotonic()
                result_file = Path(folder) / f"{restarts}.json"
                process = subprocess.Popen(
                    self._command(),
                    # What the spider prints goes to the terminal, but not to a program
                    # that reads our output.
                    stdout=sys.stderr.fileno(),
                    env=os.environ
                    | {
                        RESULT_FILE: str(result_file),
                        # Compiled files are only as exact as one second, so a quick
                        # second change could go unnoticed.
                        "PYTHONDONTWRITEBYTECODE": "1",
                    },
                )
                try:
                    has_changed = self._wait_for_process(
                        process, may_restart=restarts < MAX_RESTARTS
                    )
                finally:
                    _stop(process)
                if not has_changed:
                    break
                restarts += 1
            seconds = time.monotonic() - started_at
            self._report(_read_result(result_file), process.returncode, seconds)
        if restarts == MAX_RESTARTS and (changed := self._changed_files()):
            names = ", ".join(sorted(map(_short_path, changed)))
            text = (
                f"{names} changed again during the replay. Save a file to replay again."
            )
            print(f"{one_line(text)}\n", flush=True)
            self._seen = self._snapshot()

    def _command(self) -> list[str]:
        # Scrapy removes the name of the command from sys.argv.
        command = [sys.executable, *sys.orig_argv[1:]]
        if self._last is None:
            return command
        if not os.path.exists(self._last["recording"]):
            print("The recording was deleted, so the newest one is used from now on.")
            self._last = None
            return command
        # A crawl in the meantime must not change what is compared.
        return [*command, "--run", self._last["run"]]

    def _wait_for_process(
        self, process: subprocess.Popen[Any], *, may_restart: bool
    ) -> bool:
        """Return whether a file changed before the process ended."""
        while process.poll() is None:
            _pause()
            if may_restart and self._changed_files():
                self._wait_until_quiet()
                return True
        return False

    def wait_for_change(self) -> None:
        while not self._changed_files():
            _pause(max(SECONDS_BETWEEN_CHECKS, self._check_seconds / MAX_SHARE_OF_TIME))
        self._wait_until_quiet()

    def _changed_files(self) -> set[str]:
        started_at = time.monotonic()
        now = self._snapshot()
        self._check_seconds = time.monotonic() - started_at
        return {
            path
            for path in now.keys() | self._seen.keys()
            if now.get(path) != self._seen.get(path)
        }

    def _wait_until_quiet(self) -> None:
        """An editor or a tool can save several files one after another."""
        before = self._snapshot()
        while True:
            _pause()
            now = self._snapshot()
            if now == before:
                return
            before = now

    def _snapshot(self) -> Snapshot:
        found: Snapshot = {}
        for path in {*python_files(self._folder), *self._other_files}:
            if (state := _state_of(path)) is not None:
                found[path] = state
        return found

    def _report(
        self, data: dict[str, Any] | None, exit_code: int, seconds: float
    ) -> None:
        clock = time.strftime("%H:%M:%S")
        if data is None:
            text = f"The replay ended with code {exit_code}, and without a result."
            print(f"{clock}  {text}\n", flush=True)
            return
        self._watch_also(data.pop("files"))
        if "error" in data:
            print(f"{clock}  {printable(data['error']).rstrip()}\n", flush=True)
            return
        print(f"{clock}  {summary(data)}  ({seconds:.1f} s)")
        lines = [*changes(self._last, data), *selectors(data)]
        print(printable("\n".join([*lines, ""])), flush=True)
        self._last = data

    def _watch_also(self, files: list[str]) -> None:
        for path in {*files} - self._other_files - self._seen.keys():
            self._other_files.add(path)
            if (state := _state_of(path)) is not None:
                self._seen[path] = state


def _state_of(path: str) -> tuple[int, int] | None:
    try:
        status = os.stat(path)
    except OSError:
        # Deleted, or being replaced by an editor.
        return None
    return status.st_mtime_ns, status.st_size


def _stop(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(SECONDS_TO_STOP)
    except subprocess.TimeoutExpired:
        pass
    finally:
        # Also after a second Ctrl-C.
        process.kill()
        process.wait()


def _read_result(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# In the process that was started


def end_with_parent() -> None:
    """End this process if the watching one is gone, however it ended."""
    parent = os.getppid()

    def check() -> None:
        while os.getppid() == parent:
            time.sleep(1)
        os._exit(1)

    threading.Thread(target=check, daemon=True).start()


def write_result(
    path: Path, data: dict[str, Any], error: BaseException | None = None
) -> None:
    files = {*_own_files(), *_files_in(error)}
    unfinished = path.with_suffix(".part")
    text = json.dumps(data | {"files": sorted(files)})
    unfinished.write_text(text, encoding="utf-8")
    unfinished.replace(path)


def _own_files() -> Iterator[str]:
    """The files of the project that are loaded."""
    for module in [*sys.modules.values()]:
        file = getattr(module, "__file__", None)
        if isinstance(file, str) and file.endswith(".py") and _is_own(file):
            yield file


def _files_in(error: BaseException | None) -> Iterator[str]:
    """The files of the project that an error names. They were not loaded."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        files = [frame.filename for frame in traceback.extract_tb(error.__traceback__)]
        if isinstance(error, SyntaxError) and error.filename:
            files.append(error.filename)
        yield from filter(_is_own, files)
        error = error.__cause__ or error.__context__


def _is_own(file: str) -> bool:
    package = str(Path(__file__).parents[1])
    return not is_library_file(file) and not file.startswith(package)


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
