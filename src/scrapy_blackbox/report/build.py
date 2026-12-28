"""Puts the data, the program and the styles of a report into one file."""

from __future__ import annotations

import json
import os
import re
from base64 import b64encode
from hashlib import sha256
from html import escape
from importlib.resources import files
from pathlib import Path
from typing import Any
from uuid import uuid4

from scrapy_blackbox.report.collect import Contents, ReportOptions, collect
from scrapy_blackbox.store.runs import Run
from scrapy_blackbox.text import without_special_numbers

DEFAULT_OPTIONS = ReportOptions()


def write_report(
    run: Run, target: Path, options: ReportOptions = DEFAULT_OPTIONS
) -> None:
    """Write the report of a run. It replaces an older one."""
    page = render(collect(run, options)).encode("utf-8", "replace")
    unfinished = target.with_name(f".{target.name}.{uuid4().hex[:8]}.part")
    try:
        # It holds the same private data as the recording.
        descriptor = os.open(unfinished, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with open(descriptor, "wb") as file:
            file.write(page)
        os.replace(unfinished, target)
    finally:
        unfinished.unlink(missing_ok=True)


def render(contents: Contents) -> str:
    assets = files(__package__) / "assets"
    template, style, script = (
        (assets / name).read_text(encoding="utf-8")
        for name in ("report.html", "report.css", "report.js")
    )
    spider = contents.data["run"]["spider"]
    parts = {
        "title": escape(f"{spider}: crawl report"),
        "style": style,
        "script": script,
        # Only this script may run, and nothing that a saved page brings along.
        "script_hash": b64encode(sha256(script.encode()).digest()).decode("ascii"),
        "data": _json_in_html(contents.data),
        "bodies": "\n".join(
            f'<script type="text/plain" id="body-{escape(name)}">{body}</script>'
            for name, body in contents.bodies.items()
        ),
    }
    # In one pass, so that nothing in the data can be taken for a part.
    return re.sub(r"\{\{(\w+)\}\}", lambda match: parts[match[1]], template)


def _json_in_html(data: dict[str, Any]) -> str:
    """JSON that cannot end the element it is in, whatever text it holds."""
    text = json.dumps(without_special_numbers(data), separators=(",", ":"))
    for character in "<>&":
        text = text.replace(character, f"\\u{ord(character):04x}")
    return text
