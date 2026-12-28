# scrapy-blackbox

A flight recorder for [Scrapy](https://scrapy.org) spiders. It records what
happens in a crawl, so you can find out why an item is missing, even after the
page has changed.

> **This is an alpha release.** Settings, commands and the file format can still
> change, and a later version may not read recordings made by this one.

## Why

When a site changes its HTML, a spider often keeps running and quietly returns
empty fields. By the time you notice, the page that broke it is gone.
scrapy-blackbox keeps that page, and the chain of requests that led to it. Then it
runs your repaired code on the saved pages, without the network.

## Install

You need Python 3.11 or later and Scrapy 2.20 or later.

```sh
pip install --pre scrapy-blackbox
```

If pip tries to compile `cryptography` (this happens on Intel Macs), add
`--only-binary cryptography`.

## Quick start

1. Add the add-on to the `settings.py` of your project:

   ```python
   ADDONS = {"scrapy_blackbox.Addon": 500}
   ```

2. Record a crawl. Nothing is recorded until you enable it:

   ```sh
   scrapy crawl shop -s BLACKBOX_ENABLED=1
   ```

3. Ask what happened to a page:

   ```sh
   scrapy blackbox why shop https://shop.example/p/123
   ```

   ```text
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
   Replay: scrapy blackbox replay shop --url https://shop.example/p/123
   ```

4. Repair the code, and run it on the saved pages:

   ```sh
   scrapy blackbox replay shop
   ```

   ```text
   Replayed 312 pages of shop, run 20261227-091502-3f2a1c
     same    270
     fixed    41
     broken    1

   broken: 1 page, parse_product: "name" is empty now
     https://shop.example/p/987
       name: Relay -> (empty)

   fixed: 41 pages, parse_product: "price" has a value now
     https://shop.example/p/123
     https://shop.example/p/124
     https://shop.example/p/125
     ... and 38 more
       price: (empty) -> 9.50

   Selectors that matched nothing on pages with a problem:
     shop/spiders/shop.py:13  h1.title::text  1 of 312 pages of parse_product
   ```

Say which fields must never be empty:

```python
BLACKBOX_REQUIRED_FIELDS = {"ProductItem": ["name", "price"]}
```

The recorder also learns by itself which fields are normally filled. See
[Field warnings](#field-warnings).

## Privacy

**Treat a recording like the data that you scrape. Do not share it, and do not
commit it to Git.** Add `.scrapy/` to your `.gitignore`.

A recording contains page bodies, items, URLs, response headers, error messages and
tracebacks, which can include personal data. It also names your computer, the Git
commit and the arguments given with `-a`.

Secrets are removed by name before anything is saved, such as `token`, `password`,
`api_key`, `session_token`, `Cookie` or `Authorization` in URLs, headers, `meta` and callback
arguments, and the logins of proxies. That has limits:

- A secret with another name **is saved**, unless you add the name to
  `BLACKBOX_REDACT_PARAMS`, `BLACKBOX_REDACT_HEADERS` or `BLACKBOX_REDACT_META`.
- Page bodies are saved as they are.
- Inside items only URLs are cleaned, so an item field named `token` is saved.
- A secret inside other text is saved, such as `{"token": "..."}` in a string.

Request bodies are not saved, and request headers only if the download failed.

## Commands

```sh
scrapy blackbox why <spider> <url>          # what happened to this page?
scrapy blackbox show <spider> <url>         # print the saved page
scrapy blackbox show <spider> <url> --open  # open it in a browser
scrapy blackbox replay <spider>             # run the current code on saved pages
scrapy blackbox replay <spider> --watch     # again each time you save the code
scrapy blackbox export <spider> --failed    # write the failed pages to one file
scrapy blackbox report <spider> --open      # see the crawl in your browser
scrapy blackbox diff <spider> --field price # why is it empty? compare with a good page
scrapy blackbox slow <spider>               # what limits the speed of the crawl?
scrapy blackbox accept <spider>             # the site changed: empty fields are right
scrapy blackbox runs [spider]               # list the recordings
scrapy blackbox clean [spider]              # show what can be deleted
scrapy blackbox clean [spider] --yes        # delete it
```

`why` and `show` use the newest run, or the one that you name with `--run`. They
follow retries and redirects. A page is also found by its `key`, or without its
query. If the recording does not say what happened, `why` says so.

`show --open` displays the page without its scripts, images and external styles,
because a saved page comes from somebody else's website. The file that it opens
stays in the temporary folder of your computer.

Every command that reads one run can use an export or a copied recording instead of the
folder: `--file shop.db`.

`clean --all --yes` also deletes protected runs, of every spider if you name none.
A run that is still being recorded is never deleted.

The commands can print JSON with `--json`. The exit code is 0
if all is well, 1 if `why`, `replay` or `diff` found a problem, and 2 if there was nothing to
work with. A page that fails as in the crawl is a problem too. If a
spider sets `BLACKBOX_DIR` in its `custom_settings`, tell the commands with `--dir`.

## Report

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

## Replay

A replay calls the callbacks of your current code with the saved pages, and compares
their items and the requests that they follow with those of the crawl. `start()`, the
pipelines and the downloads do not run. Your spider middlewares do.

| Result | Meaning |
|---|---|
| `same` | No difference. The order of items and requests does not matter |
| `fixed` | A value or an item was missing, or there was an error. Now all is well, and nothing else is different |
| `broken` | A field, an item or a followed request is lost, or there is a new error |
| `changed` | Another difference, such as another price, or a page that still fails in another way |
| `uncertain` | A difference, but the callback used something that is not in the recording |
| `cannot replay` | The reason is shown, such as a request that the callback awaits for the first time |

Choose pages with `--url`, `--request`, `--callback`, `--tag` or `--failed`, and at most
some with `--limit`. `--field price` compares only that field, and fields in
`BLACKBOX_IGNORE_FIELDS` never count. The spider gets the `-a` arguments of the crawl,
which you can replace with `-a`.

### While you write a spider

Record a few pages once, and then let the replay run again each time you save a file:

```sh
scrapy crawl shop -s BLACKBOX_ENABLED=1 -s BLACKBOX_BODY=all -s CLOSESPIDER_PAGECOUNT=20
scrapy blackbox replay shop --watch
```

```text
14:02:11  20 pages: 18 same, 2 broken  (1.4 s)
  now broken: 2 pages, parse_product: "price" is empty now
    https://shop.example/p/123
    https://shop.example/p/124
  matched nothing:
    shop/spiders/shop.py:13  .price-old::text  2 of 18 pages of parse_product
```

It replays 20 pages, failed ones first, unless you give another `--limit`. After the first
time it shows only which results are different, and the selectors that still match nothing.
A mistake in the code is shown, and it goes on watching. It watches the Python files in the
folder of `scrapy.cfg`, except in hidden folders, and those that the spider loads from
elsewhere. It keeps using the same recording until you start it again.

### What to know

If your `start()` prepares something that callbacks need, give the spider a method that
does the same. It can be `async`:

```python
def blackbox_replay_setup(self):
    self.currency = "EUR"
```

- **Only replay recordings that you trust.** They choose which methods of the spider
  are called, and with which arguments.
- Connections made by Python code are blocked and listed. Libraries written in C, such
  as curl and some database drivers, can still connect.
- Your spider's own code runs, also `closed()`. It can check the setting
  `BLACKBOX_REPLAY`.
- State that callbacks build up, such as a set of seen products, can differ, because
  only the saved pages are replayed.
- If a script started the crawl, its spider arguments are not saved. Pass them with `-a`.
- Followed requests are compared by method, URL, body and callback, but not by their
  `meta`, `cb_kwargs` or headers.
- A value that is different in every run, such as `list(set(...))` or the current time,
  is `changed`. Put its field in `BLACKBOX_IGNORE_FIELDS`.
- Selectors are found in calls of `css()` and `xpath()`. `re()` alone, `jmespath`, JSON,
  link extractors, code in Twisted threads and the declarative fields of web-poet are
  not tracked.
- Page objects of scrapy-poet work. An item that a page object builds with a second
  download, before the callback starts, cannot be replayed.

## Compare with a good page

A field is empty, and you do not know what changed on the site:

```sh
scrapy blackbox diff shop --field price
```

```text
Bad page:  https://shop.example/p/123
Good page: https://shop.example/p/123

          bad page                good page
  run     20261227-091502-3f2a1c  20261220-090114-a81f07
  status  200                     200
  size    142 KB                  140 KB
  title   Relay                   Relay
  price   (empty)                 £9.50

Likely cause: the selector. The bad page has the value in a new place. If that is the
right one, the selector needs a change.

In the good page: div.product > p.price
                  "£9.50"
In the bad page:  div.product > p.cost
                  "£9.50"

What differs inside of div.product  (- good page, + bad page):
  div.product
    h1.name
-   p.price   <- here
+   p.cost   <- here
```

- The bad page is the newest one of the run that lacks the field, or the one whose URL you
  give. Without `--field` it is a required field, or one that the run lost.
- The good page has the same item in an earlier run, or else another item of the same
  callback. On a list, only the part of the page around the item is compared. The last good pages are [never deleted](#limits), so there is one even
  if the site has been broken for weeks.
- It works with HTML, XML and JSON. Only tags, ids, classes and a few attributes such as
  `itemprop` are compared, and not the text.
- **The cause is likely, not certain.** If the pages do not show it, for example because the
  spider calculates the value, the answer is "unknown".

## Find out what is slow

`scrapy blackbox slow shop` divides the time of a crawl into stages, and names the one that
most likely limits it: the server, your own limits such as `DOWNLOAD_DELAY`, the callbacks
or the item pipelines. It also lists the slowest callbacks and domains, and the time lost to
retries.

- Times of pages overlap, so they do not add up to the time of the crawl. While a normal
  callback or pipeline runs, everything else waits. So a second in your code counts more
  than a second of one of many downloads.
- The time of an `async` callback includes what it awaits, except for downloads.
- If your code blocks, such as a pipeline or `start()` with `time.sleep()`, downloads seem to
  take longer too, since Scrapy only notices their end afterwards.
- It needs the level `events` or `full`. If a recording does not have all requests, it only
  shows the times of the saved ones, and names no bottleneck.

## Settings

They work in `settings.py`, in the `custom_settings` of a spider, and with `-s`. A
value that is not allowed stops the spider at the start.

| Setting | Default | Meaning |
|---|---|---|
| `BLACKBOX_ENABLED` | `False` | Turns recording on |
| `BLACKBOX_RECORD` | `"full"` | How much to record: `"none"`, `"failures"`, `"events"` or `"full"` |
| `BLACKBOX_BODY` | `"smart"` | Which pages to keep: `"none"`, `"smart"` or `"all"` |
| `BLACKBOX_SAMPLE` | `0.01` | The share of good pages that `smart` keeps |
| `BLACKBOX_FIRST_N` | `20` | The first good pages of each callback, which are always kept |
| `BLACKBOX_RULES` | `[]` | Other options for some requests. See [Rules](#rules) |
| `BLACKBOX_REQUIRED_FIELDS` | `{}` | Fields that must not be empty, for each item class or `"*"` |
| `BLACKBOX_WATCH_FIELDS` | `True` | Warns if a field is suddenly empty. See [Field warnings](#field-warnings) |
| `BLACKBOX_IGNORE_FIELDS` | `[]` | Fields that a replay does not compare, such as a date |
| `BLACKBOX_EMPTY_IS_FAILURE` | `True` | A callback that yields nothing counts as a failure |
| `BLACKBOX_DIR` | `"blackbox"` | The folder for recordings, inside `.scrapy` unless it is absolute |
| `BLACKBOX_EXPORT_URI` | `None` | Where to upload each recording. See [Recordings from a server](#recordings-from-a-server) |
| `BLACKBOX_REPORT` | `"off"` | Write a [report](#report) after each crawl: `"off"`, `"failures"` or `"always"` |
| `BLACKBOX_REPORT_MAX_MB` | `25` | The size limit of a report |
| `BLACKBOX_REPORT_BODIES` | `True` | Put saved pages in the report |
| `BLACKBOX_KEEP_RUNS` | `10` | How many runs to keep for each spider, besides protected ones |
| `BLACKBOX_MAX_RUN_MB` | `500` | The size limit of a run |
| `BLACKBOX_MAX_BODY_KB` | `5120` | Larger pages are recorded without their body |
| `BLACKBOX_BUFFER_MB` | `64` | Memory for pages that wait to be saved |
| `BLACKBOX_CONTENT_TYPES` | text, HTML, JSON, XML | Types whose bodies can be saved, such as `"text/*"` |
| `BLACKBOX_REDACT_HEADERS` | `[]` | More headers to hide |
| `BLACKBOX_REDACT_PARAMS` | `[]` | More URL parameters to hide |
| `BLACKBOX_REDACT_META` | `[]` | More keys of `meta` and `cb_kwargs` to hide |

The levels of `BLACKBOX_RECORD`:

- `none`: only requests that ask for it in their metadata.
- `failures`: failed requests with all requests that led to them, and the first good
  pages of each callback. Other requests are only counted. Use it for large crawls.
- `events`: URLs, status codes, times, results and errors, but no data.
- `full`: also items, callback arguments and pages. Use it while developing.

`smart` keeps the page of every failure, the first good pages of each callback, and
a sample of the rest.

## Field warnings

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

## Recordings from a server

`scrapy blackbox export shop` writes the newest recording to one file, also while the crawl
is running. With `--failed`, `--url`, `--callback`, `--tag` or `--limit` it only holds these
pages and failed downloads, the pages that their callbacks awaited, and the requests that
led to them. Copy the
file to your computer, and use it there:

```sh
scrapy blackbox export shop --failed -o failed.db
scrapy blackbox replay shop --file failed.db
```

If the disk of the server is temporary, let every crawl upload its recording at the end:

```python
BLACKBOX_EXPORT_URI = "s3://my-bucket/recordings/%(spider)s/%(run_id)s.db"
```

- It uses the storages of Scrapy's feed exports, with their settings and requirements: S3,
  Google Cloud Storage, FTP, local folders, and those in `FEED_STORAGES`.
- `%(spider)s`, `%(run_id)s` and `%(time)s` are filled in.
- If the upload fails, that is logged and counted in `blackbox/uploads_failed`. The items
  are not affected, and the local file stays.
- The spider ends after the upload. An FTP server that does not answer delays it by a
  minute at most, or by the seconds in Scrapy's `UPLOAD_TIMEOUT`.

An export holds the same private data as the recording. Read [Privacy](#privacy) before you
send it to somebody.

## Rules

Rules change options for some requests without touching the spider's code. The first rule
that fits is used:

```python
BLACKBOX_RULES = [
    {"callback": "parse_listing", "record": "events"},
    {"url": r"/product/", "sample": 0.05},
    {"domain": "cdn.example.com", "record": "none"},
]
```

- `callback` is the exact name, `url` a regular expression that is searched in the URL (or
  in the `key` of the request), `domain` includes subdomains, and `tag` is one of the tags
  in the metadata. All that a rule names must fit.
- The options are `record`, `body`, `sample`, `required`, `tags` and `report`.
- Metadata wins over a rule, and a rule wins over the settings, one option at a time.
- A mistake in a rule stops the spider at the start.

## Metadata

`meta["blackbox"]` changes the options of one request, and wins over the settings:

```python
yield Request(url, meta={"blackbox": False})  # do not record it
yield Request(url, meta={"blackbox": True})  # record all, and keep the page
yield Request(url, meta={"blackbox": "events"})  # set only the level
yield Request(
    url,
    meta={
        "blackbox": {
            "record": "full",
            "body": "all",
            "sample": 0.1,
            "key": "https://shop.example/p/123",
            "tags": ["category:relays"],
            "note": "price sometimes missing",
            "required": ["price", "sku"],
            "redact": ["login"],
            "inherit": True,
        }
    },
)
```

| Key | Meaning |
|---|---|
| `record`, `body`, `sample` | The same as the settings |
| `key` | The real address of a page that you request through a gateway |
| `tags`, `note` | Labels of your own, shown by `why --json` |
| `required` | Required fields for the items of this request, instead of the setting |
| `redact` | More keys of `meta` and `cb_kwargs` to hide |
| `report` | `True` or `False`: show this request first or never in a [report](#report) |
| `inherit` | Pass these options on to the requests that the callback yields or awaits. Their own ones win. `key` and `note` are never passed on, and `redact` is added |

Metadata cannot change the limits for safety: what is removed, and the size and type
of pages. If you copy `response.meta` to another request, these options go with it.

## Disk space

Each run is one file in `.scrapy/blackbox/<spider>/`. When it comes close to
`BLACKBOX_MAX_RUN_MB`, the pages of good requests are no longer saved, then good
requests at all, and failures last. The file can become a little larger.

When a run starts, older runs of the same spider are deleted, except for the newest
`BLACKBOX_KEEP_RUNS`. For each callback, the last run with good pages is protected.
If a field is suddenly empty in many items, the run before that is protected as
well, so that there is an example from before the site changed. So are the runs that show
which fields are normally filled, at most 10.

## Limits

- The recorder remembers every request that waits in the queue, about 500 bytes for
  each with a short URL, also with `JOBDIR`. A queue of a million requests needs
  about 500 MB more.
- Recording costs 1 to 4 ms of processor time for each page. If the site answers in
  250 ms, a crawl with 16 requests at once takes up to about 6% longer. It matters
  more if pages arrive faster than the spider can parse them.
- It is tested on Linux and macOS, but not on Windows.

## Roadmap

| Version | Theme |
|---|---|
| 0.1 | Record crawls, explain missing items, replay callbacks offline |
| 0.2 | Warn when a field stops being filled, watch mode, export |
| 0.3 | HTML report |
| 0.4 | Compare good and broken pages, find bottlenecks |
| 1.0 | Stable settings, commands and file format |

## Contributing

Bug reports, ideas and pull requests are welcome. Start with
[CONTRIBUTING.md](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/CONTRIBUTING.md),
and please follow the
[Code of Conduct](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/CODE_OF_CONDUCT.md).
To report a vulnerability, see
[SECURITY.md](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/SECURITY.md).

## Licence

[MIT](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/LICENSE)
