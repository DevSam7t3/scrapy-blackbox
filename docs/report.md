# HTML report

![The overview of a report](images/report-overview.png)

`scrapy blackbox report shop --open` writes the newest recording as one HTML file, and opens
it in your browser. It works offline, and needs no server and no Python to look at it.

1. **Overview:** how many pages need attention, and the problems, the most frequent one
   first. Each one leads to its pages.
2. **Pages** and **Items:** lists that you can search and filter.
3. **One page:** what went wrong, its items, how the spider got there, and further down the
   saved page, the headers and the times.
4. **Replay:** `scrapy blackbox replay shop --html` adds what your current code changes, with
   the old and new values and the selectors that match nothing.

To get a report after each crawl, set `BLACKBOX_REPORT` to `"failures"` (only if something
went wrong) or `"always"`. It is saved next to the recording, and deleted with it.

- It never gets larger than `BLACKBOX_REPORT_MAX_MB`. Saved pages are left out first and good
  requests next, and failures stay the longest. The overview says how many are left out.
- `meta["blackbox"]` and rules can have `"report": True` to put a request before all others,
  or `"report": False` to hide it, also in the results of a replay.
- Saved pages are shown without scripts, images and styles of the site, and cannot connect to
  anything.
- The file holds the same private data as the recording. Use `--no-bodies` to leave the saved
  pages out before you share it, but the items are still in it.

| The page of a request | After a replay |
|---|---|
| ![What went wrong on one page](images/report-page.png) | ![Old and new values](images/report-replay.png) |
