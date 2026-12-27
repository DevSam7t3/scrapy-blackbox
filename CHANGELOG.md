# Changelog

This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Tests for the Scrapy behaviour the design depends on.
- A thin first version of recording pages and replaying their callbacks offline.
- `BLACKBOX_*` settings and `meta["blackbox"]` are checked.
- Secrets in URLs, `meta` and callback arguments are removed before saving.
- A recording holds every request with its parent, attempts and times, every page
  with the reasons why it failed, and every item with its result. The levels
  `none`, `failures`, `events` and `full` choose how much of that is saved.
- `meta`, dates, decimals, tuples and item objects are saved and restored.
