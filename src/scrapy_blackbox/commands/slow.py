"""``scrapy blackbox slow``: show where the time of a crawl went."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from scrapy_blackbox.codec import decode
from scrapy_blackbox.commands.common import FINE, CommandError, Context
from scrapy_blackbox.explain import gaps
from scrapy_blackbox.store.reader import open_recording
from scrapy_blackbox.store.runs import Run
from scrapy_blackbox.text import columns, json_text, one_line, shorten
from scrapy_blackbox.timing import CrawlTimes, Stage, Times, measure

MAX_ROWS = 5

STAGE_NAMES = {
    Stage.QUEUE: "in the queue",
    Stage.TURN: "waiting for its turn",
    Stage.SERVER: "server",
    Stage.CALLBACK: "callback",
    Stage.PIPELINES: "pipelines",
}

# What limits how many downloads run at the same time.
LIMITS = (
    "DOWNLOAD_DELAY",
    "CONCURRENT_REQUESTS",
    "CONCURRENT_REQUESTS_PER_DOMAIN",
    "AUTOTHROTTLE_ENABLED",
)

# With fewer downloads at a time, a crawl hardly runs in parallel.
FEW_DOWNLOADS = 2


def slow(context: Context, arguments: list[str]) -> int:
    run = context.runs_from_chosen(arguments[0])[0]
    with open_recording(run.path) as connection:
        total = None if run.duration is None else run.duration.total_seconds()
        times = measure(connection, total)
    if not any(each.count for each in times.stages.values()):
        raise CommandError("\n".join([f"Run {run.id} has no times", *gaps(run)]))
    if context.options.json:
        print(json_text(_to_json(run, times)))
    else:
        print("\n\n".join(_paragraphs(run, arguments[0], times)))
    return FINE


def _to_json(run: Run, times: CrawlTimes) -> dict[str, Any]:
    return {
        "run": run.id,
        "bottleneck": times.bottleneck,
        **asdict(times),
        "notes": gaps(run),
    }


def _paragraphs(run: Run, spider: str, times: CrawlTimes) -> list[str]:
    result = [
        one_line(f"{spider}, run {run.id}: {seconds_text(times.total)}"),
        "Likely bottleneck: " + _advice(run, times),
    ]
    names = {STAGE_NAMES[stage]: each for stage, each in times.stages.items()}
    result.append(_table("Time of one request", names))
    result.append(
        "Do not add these up: requests overlap, and wait in the queue for the "
        "other stages.\n"
        f"Downloads at the same time: {times.parallel_downloads:.1f} on average"
    )
    if len(times.callbacks) > 1:
        result.append(_table("Callbacks", times.callbacks))
    if len(times.domains) > 1:
        result.append(_table("Domains", times.domains))
    if times.retried.count:
        lost = seconds_text(times.retried.total)
        count = times.retried.count
        word = "download was" if count == 1 else "downloads were"
        result.append(f"Retries: {count} {word} tried again, which cost {lost}")
    if notes := gaps(run):
        result.append("\n".join(f"Note: {one_line(note)}" for note in notes))
    return result


def _advice(run: Run, times: CrawlTimes) -> str:
    stage = times.bottleneck
    if stage is None:
        return (
            f"none of the stages. In {_share(times.idle, times)} of the crawl no "
            "download and no callback was active, so the spider waited for something "
            "else, such as its own start or end."
        )
    share = _share(times.explained[stage], times)
    if stage is Stage.TURN:
        text = (
            f"the limits of the project, for {share} of the crawl. Requests were "
            "ready, but had to wait for the download delay or for other downloads."
        )
        if limits := _limits(run):
            text += f"\nThis run had {limits}."
        return text
    if stage is Stage.SERVER:
        text = f"the server or the network, for {share} of the crawl."
        if times.is_mostly_retries:
            text += " Most of it went into downloads that failed and were tried again."
        elif times.parallel_downloads < FEW_DOWNLOADS:
            text += (
                " The downloads ran nearly one after another. More of them can run at "
                "the same time if the spider yields more requests at once."
            )
        return text
    if stage is Stage.CALLBACK:
        name = next(iter(times.callbacks))
        return (
            f"the callbacks, for {share} of the crawl, most of all {one_line(name)}. "
            "While a callback runs, nothing else does, unless it awaits something."
        )
    return (
        f"the item pipelines, for {share} of the crawl. A pipeline that waits for a "
        "database or a file stops the whole crawl, unless it is async."
    )


def _limits(run: Run) -> str:
    settings = json.loads(run.row["settings_json"] or "{}")
    values = {name: decode(settings.get(name)) for name in LIMITS}
    return ", ".join(f"{name}={value}" for name, value in values.items() if value)


def _share(seconds: float, times: CrawlTimes) -> str:
    share = min(1.0, seconds / times.total) if times.total else 0.0
    return f"{share:.0%}"


def _table(title: str, rows: dict[str, Times]) -> str:
    cells = [["", "requests", "median", "95% below", "in total"]]
    shown = [(name, each) for name, each in rows.items() if each.count]
    cells += [
        [
            shorten(name),
            str(each.count),
            seconds_text(each.median),
            seconds_text(each.slowest),
            seconds_text(each.total),
        ]
        for name, each in shown[:MAX_ROWS]
    ]
    more = len(shown) - MAX_ROWS
    text = f"{title}:\n{columns(cells, '  ')}"
    return text if more <= 0 else f"{text}\n  ... and {more} more"


def seconds_text(seconds: float) -> str:
    if seconds < 0.001:
        return "0 ms" if seconds <= 0 else "< 1 ms"
    if seconds < 0.9995:
        return f"{seconds * 1000:.0f} ms"
    if seconds < 59.95:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes} min {rest} s"
    return f"{minutes // 60} h {minutes % 60} min"
