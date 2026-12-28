"""``scrapy blackbox accept``: make a run the new normal for field warnings."""

from __future__ import annotations

from scrapy_blackbox.commands.common import FINE, CommandError, Context
from scrapy_blackbox.commands.text import json_text, one_line
from scrapy_blackbox.inputs import callback_text
from scrapy_blackbox.store.baseline import write_accepted_run
from scrapy_blackbox.store.protection import ENOUGH_ITEMS
from scrapy_blackbox.store.runs import Status, find_baseline, list_runs


def accept(context: Context, arguments: list[str]) -> int:
    (spider,) = arguments
    newest = context.runs_from_chosen(spider)[0]
    candidates = context.runs_from_chosen(spider)
    if not context.options.run:
        candidates = [run for run in candidates if run.status is Status.FINISHED]
    if not candidates or candidates[0].status is not Status.FINISHED:
        raise CommandError(f"{spider} has no such run that ended normally")
    run = candidates[0]
    write_accepted_run(run.path.parent, run.id)

    normal = find_baseline(list_runs(run.path.parent)).rates
    if context.options.json:
        rates = [
            {
                "callback": callback_text(callback),
                "item_class": item_class,
                "fields": fields,
            }
            for (callback, item_class), fields in sorted(normal.items())
        ]
        print(json_text({"accepted_run": run.id, "normal": rates}))
        return FINE
    print(f"Run {run.id} is the new normal for {one_line(spider)}.")
    if run.id != newest.id:
        print(f"The newest run {newest.id} did not end normally, so it was not used.")
    if not normal:
        print(
            f"No callback yielded {ENOUGH_ITEMS} items in it, so the next run with "
            "enough items shows what is normal."
        )
    for (callback, item_class), fields in sorted(normal.items()):
        names = ", ".join(sorted(fields)) or "nothing"
        text = f"{callback_text(callback)}, {item_class}: {names}"
        print(one_line(f"Watched from now on in {text}"))
    return FINE
