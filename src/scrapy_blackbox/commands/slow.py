"""``scrapy blackbox slow``: show where the time of a crawl went."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from scrapy_blackbox.codec import decode
from scrapy_blackbox.commands.common import FINE, CommandError, Context
from scrapy_blackbox.explain import gaps, misses_requests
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

# If downloads ran in so much of the time of the code, async code was not to blame.
MANY_DOWNLOADS = 0.6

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
    is_partial = misses_requests(run)
    data = asdict(times)
    if is_partial:
        # These need all requests.
        data |= dict.fromkeys(("explained", "idle", "parallel_downloads"))
    return {
        "run": run.id,
        "bottleneck": None if is_partial else times.bottleneck,
        "is_partial": is_partial,
        **data,
        "notes": gaps(run),
    }


def _paragraphs(run: Run, spider: str, times: CrawlTimes) -> list[str]:
    is_partial = misses_requests(run)
    result = [one_line(f"{spider}, run {run.id}: {seconds_text(times.total)}")]
    if is_partial:
        result.append(
            "The bottleneck is unknown, because the recording does not have all "
            "requests. The times below are those of the saved ones."
        )
    else:
        result.append(f"Likely bottleneck: {_advice(run, times)}")
    names = {STAGE_NAMES[stage]: each for stage, each in times.stages.items()}
    result.append(_table("Time of one request", names))
    explanation = "Do not add these up, because requests overlap."
    if not is_partial and times.stages[Stage.SERVER].count:
        explanation += (
            f" On average {times.parallel_downloads:.1f} downloads ran at once."
        )
    if times.stages[Stage.PIPELINES].total > times.total / 10:
        explanation += "\nThe time of an item contains its wait for other items."
    result.append(explanation)
    if len(times.callbacks) > 1:
        result.append(_table("Callbacks", times.callbacks))
    if len(times.domains) > 1:
        result.append(_table("Domains", times.domains))
    if count := times.retried.count:
        word = "download" if count == 1 else "downloads"
        result.append(
            f"Retries: {count} {word} failed and had to be tried again. They took "
            f"{seconds_text(times.retried.median)} each (median)."
        )
    if notes := gaps(run):
        result.append("\n".join(f"Note: {one_line(note)}" for note in notes))
    return result


def _advice(run: Run, times: CrawlTimes) -> str:
    stage = times.bottleneck
    if stage is None:
        return (
            f"none. In {_share(times.idle, times)} of the crawl no download and no "
            "callback was active. The spider started, ended, or waited for something "
            "else."
        )
    share = _share(times.explained[stage], times)
    if stage is Stage.TURN:
        return (
            f"the limits of the project, for {share} of the crawl. Requests were "
            "ready, but had to wait for the download delay or for a free place."
            + _limits_text(run)
        )
    if stage is Stage.SERVER:
        text = f"the server or the network, for {share} of the crawl."
        if times.is_mostly_retries:
            text += " Most of it went into downloads that failed and were tried again."
        elif times.has_waiting_requests:
            text += (
                " More requests were waiting, so higher limits can help, if the site "
                "allows that." + _limits_text(run)
            )
        elif times.parallel_downloads < FEW_DOWNLOADS:
            text += (
                " The downloads ran nearly one after another. More of them can run at "
                "the same time if the spider yields more requests at once."
            )
        return text
    if stage is Stage.CALLBACK:
        text = (
            f"the callbacks, for {share} of the crawl, most of all "
            f"{one_line(next(iter(times.callbacks)))}. While a normal callback runs, "
            "nothing else does."
        )
    else:
        text = (
            f"the item pipelines, for {share} of the crawl. A pipeline that waits for "
            "a database or a file stops everything else, unless it is async."
        )
    if times.downloading > MANY_DOWNLOADS * times.total:
        text += (
            " If this code is async, it is not the reason, but the server or the "
            "network, since downloads ran at the same time."
        )
    return text


def _limits_text(run: Run) -> str:
    limits = _limits(run)
    return f"\nThis run had {limits}." if limits else ""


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
