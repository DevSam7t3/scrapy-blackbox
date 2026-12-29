# Field warnings

The recorder learns from earlier runs which fields are nearly always filled. If one is
suddenly empty in many items, the crawl ends with a warning:

```text
"price" was filled in 3% of 812 ProductItem items of parse_product, normally in 98%.
If this is right, tell the recorder: scrapy blackbox accept shop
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
- If the site really changed, `scrapy blackbox accept <spider>` makes the newest run the
  new normal, or the one that you name with `--run`.
- For monitors such as Spidermon, Scrapy's statistics have the number of warnings in
  `blackbox/field_warnings`, and the share in percent in
  `blackbox/dropped_field/<callback>/<item class>/<field>`.
