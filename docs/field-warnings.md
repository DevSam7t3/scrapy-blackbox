# Warnings

At the end of a crawl, the recorder compares it with earlier ones, and warns if fields are
suddenly empty or items are missing.

## Empty fields

The recorder learns from earlier runs which fields are nearly always filled. If one is
suddenly empty in many items, the crawl ends with a warning:

```text
"price" was filled in 3% of 812 ProductItem items of parse_product, normally in 98%.
If this is right, tell the recorder: scrapy blackbox accept shop --run 20261227-091502-3f2a1c
```

- A field is watched if it was filled in at least 95% of the items of a run with at least
  50 items of the kind. The first such run only learns. A field that was often empty
  before is watched after two such runs in a row.
- The warning comes if the share falls by 20 percentage points or more, in a run with at
  least 30 items of the kind. It is compared with the best earlier run, so a loss in small
  steps is noticed too.
- When a field is empty in 5 of the last 20 items, the pages of such items are kept as
  examples and count as failed, at most 50 pages for each field.
- A run without the field does not count as normal, so the next one warns again.
- Crawls that were stopped do not show what is normal, unless all of them were.
- If you often crawl only some special pages, such as one category, use another spider
  name or `BLACKBOX_WATCH_FIELDS = False` for that.
- For monitors such as Spidermon, Scrapy's statistics have the number of warnings in
  `blackbox/field_warnings`, and the share in percent in
  `blackbox/dropped_field/<callback>/<item class>/<field>`.

## Missing items

If the selector of a list breaks, the spider finds no items at all, and still ends normally.
Then the crawl ends with this warning:

```text
The crawl yielded no ProductItem items, normally at least 812.
If this is right, tell the recorder: scrapy blackbox accept shop --run 20261227-091502-3f2a1c
```

- **No items** of a class: the warning comes after a single earlier crawl, if it had at least
  10 of them.
- **Few items:** the warning comes if there are fewer than half as many as in the smallest of
  the last 10 crawls. It needs at least 3 of them with at least 30 items each.
- A crawl that lost its items does not count as normal, so the next one warns again. The runs
  that still had them are [not deleted](limits.md#disk-space) in the meantime, for up to 50
  kinds of crawls.
- **If your spider only yields new items,** a small number is normal. Turn this off with
  `BLACKBOX_WATCH_ITEMS = False`.
- Only crawls with the same arguments (`-a`) are compared, so a crawl of one category does
  not count as a small crawl of the whole shop. For an argument that is new each time, such
  as a date, there is nothing to compare with. The `_job` of Scrapyd does not matter.
- If you crawl with several arguments, such as 5 categories, set `BLACKBOX_KEEP_RUNS` to 3
  runs for each of them, so 15. For one kind of crawl it must be at least 3.
- If a script starts the crawl, its arguments are not known, and all such crawls are compared
  with each other. Use another spider name for each kind of crawl, or turn this off.
- Crawls with `JOBDIR` are not checked, since they can be a part of another one.
- Only what callbacks yield is counted. If a crawl has other items too, its number is not
  checked, and the log says so. Such items come from `start()`, from a spider middleware or
  from requests with the level `none`, or their class has no fields. A recording that reached
  its size limit does not have all items either.
- A crawl that was stopped, for example by `CLOSESPIDER_TIMEOUT`, is not checked. It counts as
  normal only if all good ones were stopped.
- Scrapy's statistics have the number of warnings in `blackbox/item_warnings`, and the number
  of items in `blackbox/few_items/<item class>`.

A page whose callback yields nothing counts as a failure and is saved. So you can find the
broken selector with `scrapy blackbox runs`, and repair it with
`scrapy blackbox replay <spider> --failed`.

## If the change is right

If the site really changed, `scrapy blackbox accept <spider>` makes the newest run the new
normal for both warnings, or the one that you name with `--run`. The number of items is only
accepted for crawls with the same arguments, so repeat it for each of them.
