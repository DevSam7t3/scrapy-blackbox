# Settings

They work in `settings.py`, in the `custom_settings` of a spider, and with `-s`. A
value that is not allowed stops the spider at the start.

| Setting | Default | Meaning |
|---|---|---|
| `BLACKBOX_ENABLED` | `False` | Turns recording on |
| `BLACKBOX_RECORD` | `"full"` | How much to record: `"none"`, `"failures"`, `"events"` or `"full"` |
| `BLACKBOX_BODY` | `"smart"` | Which pages to keep: `"none"`, `"smart"` or `"all"` |
| `BLACKBOX_SAMPLE` | `0.01` | The share of good pages that `smart` keeps, except with the level `failures` |
| `BLACKBOX_FIRST_N` | `20` | The first good pages of each callback, which are always kept |
| `BLACKBOX_RULES` | `[]` | Other options for some requests. See [Rules](rules-and-metadata.md) |
| `BLACKBOX_REQUIRED_FIELDS` | `{}` | Fields that must not be empty, for each item class. The class of a dict is `"dict"`, and `"*"` fits all |
| `BLACKBOX_WATCH_FIELDS` | `True` | Warns if a field is suddenly empty. See [Warnings](field-warnings.md) |
| `BLACKBOX_WATCH_ITEMS` | `True` | Warns if a crawl yields far fewer items than earlier ones. See [Warnings](field-warnings.md#missing-items) |
| `BLACKBOX_IGNORE_FIELDS` | `[]` | Fields that a replay does not compare, such as a date |
| `BLACKBOX_EMPTY_IS_FAILURE` | `True` | A callback that yields nothing counts as a failure |
| `BLACKBOX_DIR` | `"blackbox"` | The folder for recordings, inside `.scrapy` unless it is absolute |
| `BLACKBOX_EXPORT_URI` | `None` | Where to upload each recording. See [Recordings from a server](servers.md) |
| `BLACKBOX_REPORT` | `"off"` | Write a [report](report.md) after each crawl: `"off"`, `"failures"` or `"always"` |
| `BLACKBOX_REPORT_MAX_MB` | `25` | The size limit of a report |
| `BLACKBOX_REPORT_BODIES` | `True` | Put saved pages in the report |
| `BLACKBOX_KEEP_RUNS` | `10` | How many older runs to keep for each spider when a new one starts, besides protected ones |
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

## Examples

While you write a spider, keep every page:

```python
BLACKBOX_ENABLED = True
BLACKBOX_BODY = "all"
```

For a large crawl every night, keep the failures and get a report about them:

```python
BLACKBOX_ENABLED = True
BLACKBOX_RECORD = "failures"
BLACKBOX_FIRST_N = 50  # good pages of each callback, to compare with
BLACKBOX_REQUIRED_FIELDS = {"ProductItem": ["name", "price"], "*": ["url"]}
BLACKBOX_REPORT = "failures"
BLACKBOX_REPORT_MAX_MB = 10
BLACKBOX_REPORT_BODIES = False
BLACKBOX_EXPORT_URI = "s3://my-bucket/recordings/%(spider)s/%(run_id)s.db"
```

If the disk or the memory is small:

```python
BLACKBOX_KEEP_RUNS = 3
BLACKBOX_MAX_RUN_MB = 100
BLACKBOX_MAX_BODY_KB = 1024
BLACKBOX_BUFFER_MB = 16
```

Other options for some requests:

```python
BLACKBOX_RULES = [{"domain": "cdn.example.com", "record": "none"}]
```

Special cases:

```python
BLACKBOX_DIR = "/var/lib/recordings"  # another folder
BLACKBOX_CONTENT_TYPES = ["text/html", "application/json"]  # only these pages
BLACKBOX_IGNORE_FIELDS = ["scraped_at"]  # different each time, so do not compare it
BLACKBOX_EMPTY_IS_FAILURE = False  # callbacks often yield nothing, and that is right
BLACKBOX_WATCH_FIELDS = False  # no warnings about empty fields
BLACKBOX_WATCH_ITEMS = False  # the spider only yields new items, so few are normal
```

Only for one spider:

```python
class ShopSpider(scrapy.Spider):
    name = "shop"
    custom_settings = {"BLACKBOX_ENABLED": True, "BLACKBOX_SAMPLE": 0.1}
```

Only for one crawl:

```sh
scrapy crawl shop -s BLACKBOX_ENABLED=1 -s BLACKBOX_REPORT=always
```
