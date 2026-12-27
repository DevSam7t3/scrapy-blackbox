"""``scrapy blackbox show``: print a saved page, or open it in a browser."""

from __future__ import annotations

import sys
import tempfile
import webbrowser
import zlib
from html import escape
from pathlib import Path

from scrapy_blackbox.commands.common import (
    FINE,
    CommandError,
    Context,
    print_json,
    printable,
)
from scrapy_blackbox.commands.find import find_request
from scrapy_blackbox.commands.why import BODY_TEXTS
from scrapy_blackbox.outcomes import BodyState

# A saved page comes from somebody else's website. The sandbox stops its scripts
# and forms, and the policy stops every connection.
PREVIEW = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy"
  content="default-src 'none'; style-src 'unsafe-inline'; img-src data:">
<title>{title}</title>
<style>
  body {{ margin: 0; display: flex; flex-direction: column; height: 100vh; }}
  p {{ margin: 0; padding: 8px; font: 14px sans-serif; background: #eee; }}
  iframe {{ flex: 1; border: 0; }}
</style>
</head>
<body>
<p>{title}<br>A saved copy. Scripts, images and styles from the site do not load.</p>
<iframe sandbox="" srcdoc="{page}"></iframe>
</body>
</html>
"""


def show(context: Context, arguments: list[str]) -> int:
    spider, url = arguments[0], arguments[1] if len(arguments) == 2 else None
    with find_request(context, spider, url) as (recording, _, request, _):
        page = recording.page(request)
        if page is None:
            raise CommandError("It has no page. Use why to see what happened.")
        compressed = recording.body(page)
        if compressed is None:
            state = BodyState(page["body_state"])
            raise CommandError(f"The body was {BODY_TEXTS[state]}")
        body = zlib.decompress(compressed)
    encoding = page["encoding"] or "utf-8"
    text = body.decode(encoding, "replace")
    if context.options.open:
        path = _write_preview(page["url"], text, page["response_class"])
        webbrowser.open(path.as_uri())
        print(f"Opened {path}")
    elif context.options.json:
        names = ("url", "status", "encoding", "response_class")
        print_json({name: page[name] for name in names} | {"body": text})
    elif sys.stdout.isatty():
        print(printable(text))
    else:
        # Exactly as it was, for a file or another program.
        sys.stdout.flush()
        sys.stdout.buffer.write(body)
        sys.stdout.flush()
    return FINE


def _write_preview(url: str, text: str, response_class: str) -> Path:
    """Write a page that shows the saved one, and return its path."""
    is_html = response_class == "HtmlResponse"
    page = text if is_html else f"<pre>{escape(text)}</pre>"
    preview = PREVIEW.format(title=escape(url), page=escape(page))
    # Only the owner can read a file that this function creates.
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", prefix="blackbox-", suffix=".html", delete=False
    ) as file:
        file.write(preview)
    return Path(file.name)
