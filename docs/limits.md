# Limits

## What it costs

- The recorder remembers every request that waits in the queue, also with `JOBDIR`. Each
  needs about 500 bytes at the levels `none` and `failures`, and about 1,000 at `events` and
  `full`. So a queue of a million requests needs 500 MB to 1 GB more.
- Recording costs 1 to 4 ms of processor time for each page. In a test with 45 pages a second,
  the crawl took 5 to 7% longer. A crawl that waits for a download delay hardly gets slower,
  and one that is busy with parsing all the time gets slower by up to 25%.
- It is tested on Linux and macOS, but not on Windows.

## Disk space

Each run is one file in `.scrapy/blackbox/<spider>/`. When it comes close to
`BLACKBOX_MAX_RUN_MB`, the pages of good requests are no longer saved, then good
requests at all, and failures last. The file can become a little larger.

When a run starts, older runs of the same spider are deleted, except for the newest
`BLACKBOX_KEEP_RUNS`. For each callback, the last run with good pages is protected.
If a field is suddenly empty in many items, the run before that is protected as
well, so that there is an example from before the site changed. So are the runs that show
which fields are normally filled, at most 10.

While items are missing, the last run that warned about it and up to 3 runs that still had them
are protected too, for at most 10 kinds of crawls. This ends with `accept`.

## What it cannot do

- **Browsers:** it records what Scrapy receives. If a page is made by a browser, such as with
  scrapy-playwright, the recording has the finished page, but not the steps of the browser.
- **Replay without network:** connections made by Python code are blocked and listed.
  Libraries written in C, such as curl and some database drivers, and programs that the
  spider starts can still connect.
- **Replay without changes:** some callbacks cannot be repeated exactly. See
  [What a replay cannot do](replay.md#what-a-replay-cannot-do).
- **Likely causes:** the answers of `diff` and `slow` are likely, and not certain.

## Compatibility

Recordings of all earlier versions can be opened, and a test for each release checks that.
Until version 1.0, settings, commands and the file format can still change. The
[changelog](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/CHANGELOG.md) says so
when they do.
