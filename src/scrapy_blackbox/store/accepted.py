"""Remembers which runs the user called normal with ``scrapy blackbox accept``."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

# Lies next to the recordings, so that nothing in them has to change.
ACCEPTED_FILE = "accepted-run.json"


@dataclass(frozen=True, slots=True)
class Accepted:
    """The ids of the accepted runs. They are empty if there are none."""

    # The newest decision. It says which fields are normally filled.
    run: str = ""
    # The run for each kind of crawl. It says how many items are normal.
    kinds: dict[str, str] = field(default_factory=dict)

    def run_for(self, kind: str) -> str:
        if not self.kinds:
            # Before version 0.6 there was only one for all.
            return self.run
        return self.kinds.get(kind, "")

    @property
    def newest(self) -> str:
        return max(self.run, *self.kinds.values(), "")


def read_accepted(folder: Path) -> Accepted:
    """Raises ``ValueError`` or ``OSError`` if the file is damaged."""
    path = folder / ACCEPTED_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Accepted()
    kinds = data.get("kinds", {}) if isinstance(data, dict) else None
    if not isinstance(kinds, dict):
        raise ValueError(f"{path} has the wrong form")
    if not all(isinstance(run, str) for run in (data.get("run"), *kinds.values())):
        raise ValueError(f"{path} has the wrong form")
    return Accepted(data["run"], kinds)


def write_accepted(folder: Path, run: str, kind: str) -> None:
    """Remember a run, which can be older than the one that was accepted before."""
    try:
        before = read_accepted(folder)
    except (OSError, ValueError, RecursionError):
        # It was of no use, and the user decides again.
        before = Accepted()
    # Going back undoes a mistake, but not a decision about another kind of crawl.
    is_undone = before.run_for(kind) == before.run
    newest = run if is_undone else max(run, before.run)
    data = {"run": newest, "kinds": {**before.kinds, kind: run}}
    path = folder / ACCEPTED_FILE
    # Replaced at once, so that a spider that starts now never reads half a file.
    temporary = path.with_name(f"{ACCEPTED_FILE}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data) + "\n", encoding="utf-8")
    temporary.replace(path)
