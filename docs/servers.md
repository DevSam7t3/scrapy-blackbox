# Recordings from a server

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

An export holds the same private data as the recording. Read [Privacy](privacy.md) before you
send it to somebody.
