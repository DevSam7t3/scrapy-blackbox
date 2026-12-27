# scrapy-blackbox

A flight recorder for [Scrapy](https://scrapy.org) spiders. It will record what
happened in a crawl, so you can replay your parsing code offline and find out
why an item is missing.

> **Status: early development.** There is no release yet. A first, thin
> version can record crawls, and replay them from Python code. There is no command
> for that yet.

## Why

When a site changes its HTML, a spider often keeps running and quietly returns
empty fields. By the time you notice, the page that broke it is gone.
scrapy-blackbox is meant to keep that page, show the chain of requests that led
to it, and let you rerun your callback on it without touching the network.

## Roadmap

| Version | Theme |
|---|---|
| 0.1 | Record crawls, explain missing items, replay callbacks offline |
| 0.2 | Warn when a field stops being filled, watch mode, export |
| 0.3 | HTML report |
| 0.4 | Compare good and broken pages, find bottlenecks |
| 1.0 | Stable settings, commands and file format |

## Requirements

- Python 3.11 or later
- Scrapy 2.20 or later

## Privacy

Recordings contain page bodies, items, error messages and tracebacks, which can
include personal data. They also name your computer, the Git commit and the
arguments of the spider. Do not share recordings or commit them to Git.

Secrets are removed from URLs, `meta` and callback arguments by name, such as
`token`, `password` or `Authorization`. A secret with another name is saved,
unless you add the name to `BLACKBOX_REDACT_PARAMS`, `BLACKBOX_REDACT_HEADERS` or
`BLACKBOX_REDACT_META`.

Only URLs are cleaned inside items, so an item field named `token` is saved. Page
bodies are saved as they are, and so is a secret inside other text, such as
`{"token": "..."}` in a string.

The recorder saves arguments given with `-a`. Arguments passed from a script are
not saved.

Response headers are saved, except for `Set-Cookie` and similar ones. Request
bodies are not saved, and request headers only if the download failed. A callback
that reads anything that was not saved can give another result in a replay.

Replay runs methods of your spider that the recording names, so only replay
recordings that you trust.

## Finding out why

```sh
scrapy blackbox why <spider> <url>          # what happened to this page?
scrapy blackbox show <spider> <url>         # print the saved page
scrapy blackbox show <spider> <url> --open  # open it in a browser
```

```
https://shop.example/p/123
Result: item yielded, but "price" is empty

  start     /catalog         200  parse          48 requests
  callback  /catalog?page=2  200  parse          48 requests
  callback  /p/123           200  parse_product  1 item

Item 1 (ProductItem): scraped
  missing: price
  name = Relay
  price = (empty)

Body: saved (142 KB)
```

Both use the newest run, or the one that you name with `--run`. They follow
retries and redirects. A page is also found by its `key`, or without its query. If
the recording does not say what happened, `why` says so.
`why` exits with 0 if all went well, 1 if something went wrong, and 2 if it found
nothing. `show --open` displays the page without its scripts, images and external
styles, because a saved page comes from somebody else's website. The file that it
opens stays in the temporary folder of your computer.

## Disk space

Each run gets one file in `.scrapy/blackbox/<spider>/`. `BLACKBOX_MAX_RUN_MB`
(500) limits its size: first the bodies of good pages are no longer saved, then
good requests, and failures the longest.

The size can be a little larger, because the limit is checked while pages are
still on their way to the disk.

When a run starts, older runs of the same spider are deleted, except for the
newest `BLACKBOX_KEEP_RUNS` (10). For each callback, the last run with good pages
is protected. If a field is suddenly empty in many items, the run before that is
protected as well, so that there is an example from before the site changed.

```sh
scrapy blackbox runs [spider]         # list the recordings
scrapy blackbox clean [spider]        # show what can be deleted
scrapy blackbox clean [spider] --yes  # delete it
```

`clean --all --yes` also deletes protected runs, of every spider if you name
none. A run that is still being
recorded is never deleted. If a spider sets `BLACKBOX_DIR` in its `custom_settings`, tell the commands
with `--dir`.

## Limits

The recorder remembers every request that waits in the queue, about 500 bytes
for each with a short URL, also with `JOBDIR`. A queue of a million requests needs
about 500 MB more.

Recording costs 1 to 4 ms of processor time for each page, depending on the level
and the number of items. If the site answers in 250 ms, a crawl with 16 requests at
once takes up to about 6% longer. It matters more if pages arrive faster than the
spider can parse them. `PYTHONPATH=src python -m tests.benchmarks.overhead`
measures it, on macOS and Linux.

## Contributing

Bug reports, ideas and pull requests are welcome. Start with
[CONTRIBUTING.md](CONTRIBUTING.md), and please follow the
[Code of Conduct](CODE_OF_CONDUCT.md). To report a vulnerability, see
[SECURITY.md](SECURITY.md).

## Licence

[MIT](LICENSE)
