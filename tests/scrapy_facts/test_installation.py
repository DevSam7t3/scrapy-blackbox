"""How a package can add commands and settings to a Scrapy project."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from scrapy.settings import BaseSettings

from tests.conftest import Crawl
from tests.crawling import SiteSpider

COMMAND_MODULE = """
from scrapy.commands import ScrapyCommand

class Hello(ScrapyCommand):
    requires_project = False

    def short_desc(self):
        return "Say hello"

    def run(self, args, opts):
        print("hello from an entry point")
"""


def test_commands_can_come_from_an_entry_point(tmp_path: Path) -> None:
    metadata = tmp_path / "hello_package-1.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: hello-package\nVersion: 1.0\n")
    (metadata / "entry_points.txt").write_text(
        "[scrapy.commands]\nhello = hello_command:Hello\n"
    )
    (tmp_path / "hello_command.py").write_text(COMMAND_MODULE)

    process = subprocess.run(
        [sys.executable, "-m", "scrapy", "hello"],
        cwd=tmp_path,
        env=os.environ | {"PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert "hello from an entry point" in process.stdout, process.stderr


def test_addons_see_the_custom_settings_of_the_spider(crawl: Crawl) -> None:
    seen: list[str] = []

    class Addon:
        def update_settings(self, settings: BaseSettings) -> None:
            seen.append(settings["EXAMPLE"])

    class Spider(SiteSpider):
        custom_settings = {"EXAMPLE": "from the spider"}  # noqa: RUF012

    crawl(Spider, {"ADDONS": {Addon: 1}, "EXAMPLE": "from the project"})

    assert seen == ["from the spider"]
