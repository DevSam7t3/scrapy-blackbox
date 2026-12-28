"""Tells the code of the project apart from the code of its packages."""

from __future__ import annotations

import re
from functools import cache

# Folders of Scrapy and other packages, and of Python itself.
LIBRARY_FOLDER = (
    r"[/\\](site-packages|dist-packages|lib[/\\]python[\d.]+|python\d+[/\\]lib)[/\\]"
)

_LIBRARY_FILE = re.compile(LIBRARY_FOLDER, re.IGNORECASE)


@cache
def is_library_file(name: str) -> bool:
    # A name such as "<string>" is not a file.
    return name.startswith("<") or _LIBRARY_FILE.search(name) is not None
