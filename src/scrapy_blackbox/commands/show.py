"""``scrapy blackbox show``: print a saved page, or open it in a browser."""

from __future__ import annotations

import re
import sys
import tempfile
import webbrowser
import zlib
from html import escape
from pathlib import Path

from scrapy_blackbox.commands.common import FINE, CommandError, Context
from scrapy_blackbox.commands.find import find_request
from scrapy_blackbox.commands.text import json_text, printable
from scrapy_blackbox.commands.why import BODY_TEXTS
from scrapy_blackbox.outcomes import BodyState

# A saved page comes from somebody else's website, which must not learn that it
# was opened. The sandbox stops scripts and forms, and the policy stops images,
# styles and frames. Neither stops every <link>, so those tags are disabled too.
PREVIEW = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy"
  content="default-src 'none'; style-src 'unsafe-inline'; img-src data:">
<meta http-equiv="x-dns-prefetch-control" content="off">
<meta name="referrer" content="no-referrer">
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

TAGS_THAT_CONNECT = re.compile(
    r"<(?=(?:link|meta|base|iframe|frame|object|embed|portal)\b)", re.IGNORECASE
)


def show(context: Context, arguments: list[str]) -> int:
    with find_request(context, arguments) as found:
        page = found.recording.page(found.request)
        if page is None:
            raise CommandError("It has no page. Use why to see what happened.")
        compressed = found.recording.body(page)
        if compressed is None:
            state = BodyState(page["body_state"])
            is_lost = state is BodyState.SAVED
            what = "is missing in this recording" if is_lost else BODY_TEXTS[state]
            raise CommandError(f"The body: {what}")
        body = zlib.decompress(compressed)
        text = decode_body(body, page["encoding"])
    is_html = page["response_class"] == "HtmlResponse"
    if context.options.open:
        path = _write_preview(page["url"], text, is_html=is_html)
        has_opened = webbrowser.open(path.as_uri())
        print(f"{'Opened' if has_opened else 'Open this file in a browser:'} {path}")
    elif context.options.json:
        names = ("url", "status", "encoding", "response_class")
        print(json_text({name: page[name] for name in names} | {"body": text}))
    elif sys.stdout.isatty():
        print(printable(text))
    else:
        # Exactly as it was, for a file or another program.
        sys.stdout.flush()
        sys.stdout.buffer.write(body)
    return FINE


def decode_body(body: bytes, encoding: str | None) -> str:
    """Decode a body. The encoding comes from a website, so it can be nonsense."""
    try:
        return body.decode(encoding or "utf-8", "replace")
    except (LookupError, ValueError):
        return body.decode("utf-8", "replace")


def _write_preview(url: str, text: str, *, is_html: bool) -> Path:
    """Write a page that shows the saved one, and return its path."""
    if is_html:
        page = TAGS_THAT_CONNECT.sub("<disabled-", text)
    else:
        page = f"<pre>{escape(text)}</pre>"
    preview = PREVIEW.format(title=escape(url), page=escape(page))
    # Only the owner can read a file that this function creates.
    with tempfile.NamedTemporaryFile(
        "wb", prefix="blackbox-", suffix=".html", delete=False
    ) as file:
        file.write(preview.encode("utf-8", "replace"))
    return Path(file.name)
