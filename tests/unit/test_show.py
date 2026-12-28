from __future__ import annotations

from html import unescape
from pathlib import Path

import pytest

from scrapy_blackbox.commands.show import _write_preview
from scrapy_blackbox.text import decode_body

HOSTILE = """
<html><head><title></title>
<LINK rel=prerender href="http://a.example/x"><link/rel=preconnect href=http://a.example>
<meta http-equiv=refresh content="0;url=http://a.example"><base href="http://a.example">
</head><body><h1>Relay</h1>
<iframe src="http://a.example"></iframe><object data="http://a.example"></object>
<embed src="http://a.example"><frame src="http://a.example">
"></iframe><script>alert(1)</script>
</body></html>
"""


@pytest.fixture
def preview(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    return _write_preview('http://a.example/"><script>', HOSTILE, is_html=True)


def test_a_page_cannot_leave_its_frame(preview: Path) -> None:
    text = preview.read_text()

    assert text.count("<iframe") == 1
    assert text.count("<script") == 0
    assert '<iframe sandbox="" srcdoc="' in text
    assert "default-src 'none'; style-src 'unsafe-inline'; img-src data:" in text


def test_tags_that_connect_to_the_site_are_disabled(preview: Path) -> None:
    text = preview.read_text()
    page = unescape(text.partition('srcdoc="')[2].partition('"></iframe>')[0]).lower()

    assert "<h1>relay</h1>" in page
    for tag in ("link", "meta", "base", "iframe", "frame", "object", "embed"):
        assert f"<{tag}" not in page
        assert f"<disabled-{tag}" in page


def test_a_page_that_is_not_html_is_shown_as_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    text = _write_preview("http://a.example", '{"a": "<b>"}', is_html=False).read_text()

    assert "&lt;pre&gt;{&amp;quot;a&amp;quot;: &amp;quot;&amp;lt;b" in text


@pytest.mark.parametrize(
    "encoding", [None, "utf-8", "klingon", "hex", "undefined", "\0"]
)
def test_a_body_can_always_be_decoded(encoding: str | None) -> None:
    assert decode_body(b"price", encoding) == "price"


def test_a_body_is_decoded_as_the_site_said() -> None:
    assert decode_body(b"\xfc", "latin-1") == "ü"


def test_odd_characters_do_not_stop_the_preview(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    text = decode_body(b"+2AA-", "utf-7")

    assert _write_preview("http://a.example", text, is_html=True).exists()
