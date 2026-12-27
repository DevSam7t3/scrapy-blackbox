# Changelog

This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Tests for the Scrapy behaviour the design depends on.
- A thin first version of recording pages and replaying their callbacks offline.
- `BLACKBOX_*` settings and `meta["blackbox"]` are checked. Only the `full` level
  has an effect so far.
- Secrets in URLs, `meta` and callback arguments are removed before saving.
- `meta`, dates, decimals, tuples and item objects are saved and restored.
