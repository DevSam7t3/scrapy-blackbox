"""Describes the run that a recording belongs to."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from scrapy import Spider
from scrapy.crawler import Crawler
from scrapy.settings import BaseSettings

from scrapy_blackbox.redact import Redactor

# All other settings are left out, because they often hold passwords.
SAVED_SETTINGS = (
    "AUTOTHROTTLE_ENABLED",
    "CONCURRENT_REQUESTS",
    "CONCURRENT_REQUESTS_PER_DOMAIN",
    "COOKIES_ENABLED",
    "DEPTH_LIMIT",
    "DOWNLOAD_DELAY",
    "DOWNLOAD_TIMEOUT",
    "RETRY_TIMES",
    "ROBOTSTXT_OBEY",
)


# The address in a rule can hold a secret, and that of an upload a login.
SETTINGS_WITH_SECRETS = ("BLACKBOX_RULES", "BLACKBOX_EXPORT_URI")


def describe_run(
    crawler: Crawler, spider: Spider, redactor: Redactor
) -> dict[str, Any]:
    """The parts of the run's row that are known when it starts."""
    spider_class = type(spider)
    return {
        "spider": spider.name,
        "spider_class": f"{spider_class.__module__}:{spider_class.__qualname__}",
        "project": crawler.settings.get("BOT_NAME"),
        "scrapy_version": _version("scrapy"),
        "python_version": platform.python_version(),
        "blackbox_version": _version("scrapy-blackbox"),
        "settings": _saved_settings(crawler.settings),
        "spider_args": _spider_args(redactor),
        "git_commit": _git_commit(),
        "pid": os.getpid(),
        "hostname": platform.node(),
    }


def _saved_settings(settings: BaseSettings) -> dict[str, Any]:
    names = [
        name
        for name in map(str, settings)
        if name.startswith("BLACKBOX_") and name not in SETTINGS_WITH_SECRETS
    ]
    values = {name: settings.get(name) for name in (*SAVED_SETTINGS, *names)}
    # Only whether there is one. The path says nothing.
    return values | {"JOBDIR": bool(settings.get("JOBDIR"))}


def _spider_args(redactor: Redactor) -> dict[str, str] | None:
    """The arguments given with ``-a`` on the command line.

    Scrapy does not keep the arguments. The attributes of the spider would show
    them too, but also everything else that the spider stores there. They are not
    known if a script started the crawl.
    """
    # Scrapy removes the name of its command from sys.argv.
    if not {"crawl", "runspider"} & {*sys.orig_argv, *sys.argv}:
        return None
    arguments: dict[str, str] = {}
    options = iter(sys.argv)
    for option in options:
        if not option.startswith("-a"):
            continue
        text = next(options, "") if option == "-a" else option[2:]
        name, separator, value = text.partition("=")
        if separator:
            arguments[name] = value
    return redactor.spider_args(arguments)


def _version(package: str) -> str | None:
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def _git_commit() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip()
