# Privacy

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

## Hide more

```python
BLACKBOX_REDACT_PARAMS = ["customer_no"]  # in URLs
BLACKBOX_REDACT_HEADERS = ["X-Internal-Key"]
BLACKBOX_REDACT_META = ["login"]  # in meta and cb_kwargs
```

To save no pages at all, set `BLACKBOX_BODY = "none"`. To save no items, pages and
arguments either, set `BLACKBOX_RECORD = "events"`. The recording still has URLs and the texts
of errors, which can contain private data.

## Before you share a recording

- An [export](servers.md) and a [report](report.md) hold the same private data. A report
  that is made with `--no-bodies` has no pages, but it still has the items.
- Do not attach a recording to a public issue.
- Only open and replay recordings that you trust. A recording chooses which methods of your
  spider a replay calls.
