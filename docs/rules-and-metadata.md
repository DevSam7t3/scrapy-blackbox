# Rules and metadata

Settings are for the whole project. Rules and metadata change options for some requests.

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
            "report": True,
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
| `report` | `True` or `False`: show this request first or never in a [report](report.md) |
| `inherit` | Pass these options on to the requests that the callback yields or awaits. Their own ones win. `key` and `note` are never passed on, and `redact` is added |

Metadata cannot change the limits for safety: what is removed, and the size and type
of pages. If you copy `response.meta` to another request, these options go with it.
