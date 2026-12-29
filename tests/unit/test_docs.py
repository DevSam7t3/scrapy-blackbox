"""The documentation must name all that users can set, and its links must work."""

from __future__ import annotations

import re
from argparse import ArgumentParser
from dataclasses import fields
from pathlib import Path

import pytest
from scrapy.settings import Settings

from scrapy_blackbox.commands.blackbox import SUBCOMMANDS, BlackboxCommand
from scrapy_blackbox.config import Config
from scrapy_blackbox.options import META_OPTIONS

ROOT = Path(__file__).parent.parent.parent
DOCS = sorted((ROOT / "docs").glob("*.md"))
REPOSITORY = "https://github.com/DevSam7t3/scrapy-blackbox/blob/main/"
PICTURES = "https://raw.githubusercontent.com/DevSam7t3/scrapy-blackbox/main/"

METADATA = sorted(META_OPTIONS)

# Scrapy adds these to every command.
OF_SCRAPY = {"--help", "--logfile", "--loglevel", "--nolog", "--profile", "--pidfile"}
OF_SCRAPY |= {"--set", "--pdb"}


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def anchors(text: str) -> set[str]:
    """The names that GitHub gives to the headings of a page."""
    without_code = re.sub(r"^```.*?^```", "", text, flags=re.MULTILINE | re.DOTALL)
    titles = re.findall(r"^#+ (.+)$", without_code, flags=re.MULTILINE)
    return {
        re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-") for title in titles
    }


@pytest.mark.parametrize("name", [f"BLACKBOX_{f.name.upper()}" for f in fields(Config)])
def test_each_setting_is_explained_and_has_an_example(name: str) -> None:
    text = read("docs/settings.md") + read("docs/privacy.md")

    assert f"| `{name}` |" in text
    assert re.search(rf"^{name} = |{name}=|\"{name}\": ", text, flags=re.MULTILINE)


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_each_command_is_explained_and_has_an_example(name: str) -> None:
    text = read("docs/commands.md")

    assert f"\n## {name}\n" in text
    assert f"\nscrapy blackbox {name}" in text


def test_each_option_of_the_commands_is_explained() -> None:
    parser = ArgumentParser(conflict_handler="resolve")
    command = BlackboxCommand()
    command.settings = Settings()
    command.add_options(parser)
    names = {
        action.option_strings[-1] for action in parser._actions if action.option_strings
    }

    text = read("docs/commands.md")

    assert "--field" in names
    missing = {name for name in names - OF_SCRAPY if name not in text}
    assert not missing


@pytest.mark.parametrize("name", METADATA)
def test_each_metadata_key_is_explained_and_has_an_example(name: str) -> None:
    text = read("docs/rules-and-metadata.md")

    assert re.search(rf"^\| .*`{name}`.* \|", text, flags=re.MULTILINE)
    assert f'            "{name}": ' in text


@pytest.mark.parametrize("path", [*DOCS, ROOT / "README.md"], ids=lambda p: p.name)
def test_links_lead_somewhere(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)\s]+)\)|(?:src|href)=\"([^\"]+)\"", text)
    for link in (first or second for first, second in links):
        target, _, anchor = link.partition("#")
        for start in (REPOSITORY, PICTURES):
            if target.startswith(start):
                file = ROOT / target.removeprefix(start)
                break
        else:
            if target.startswith("https://"):
                continue
            # PyPI also shows the README, and has no other files.
            assert path.name != "README.md" or path.parent != ROOT, link
            file = path.parent / target if target else path
        assert file.is_file(), link
        assert not anchor or anchor in anchors(file.read_text(encoding="utf-8")), link
