# Changelog

This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.6.0] - 2026-12-29

### Added

- A crawl ends with a warning if it yields no items of a class, or far fewer than earlier
  crawls with the same arguments. `BLACKBOX_WATCH_ITEMS = False` turns it off, and
  `scrapy blackbox accept` makes the new number normal. `runs` and the HTML report show it.

### Changed

- The hint below a warning names the run to accept, since a newer one can be a crawl with
  other arguments.

### Fixed

- A damaged recording of an earlier run no longer keeps a new one from being recorded.

## [0.5.1] - 2026-12-29

### Added

- `scrapy blackbox diff` shows telling headers that differ between the two pages, such as
  `server`. If a page reached the callback, and a header of Cloudflare or AWS says that it is a
  check for robots, `diff` names that as the cause, and suggests no selector.

### Fixed

- More names of old prices are recognised, such as `oldprice` and `old-price-label`, so that
  `diff` does not take the price before a sale for the new one.
- `diff` can suggest a selector that goes by a label with special spaces, such as `&nbsp;`,
  or by such a key in JSON.

## [0.5.0] - 2026-12-29

### Added

- `scrapy blackbox diff` suggests a selector for a value that has moved. It first tries it on
  other saved pages, and compares what it finds with the values of earlier runs and of pages
  that still work.

### Changed

- For fields such as `title`, `diff` prefers the main heading to menus and breadcrumbs. A name
  with a number in it, such as "The Hunger Games #1", is no longer taken for a price.

## [0.4.1] - 2026-12-29

The first release that is not an alpha. It has everything of the alpha releases below, and
opens their recordings. Version 0.4.0 was tagged, but never published.

### Added

- Documentation pages in `docs/`, with an example for every setting, metadata key and
  command.

### Fixed

- Pages can be replayed if their callback awaits requests that come from `response.follow()` or
  `request.replace()`. These were mistaken for retries.
- A downloader middleware that downloads something first, such as a token, no longer hides the
  page itself.
- `clean` and `runs` refuse `--run`. `clean --run ... --yes` ignored it, and deleted other runs.
- Clearer help and messages, for example for a misspelt command or spider.
- Stopping `replay --watch` never ends in a traceback.

## [0.4.0a1] - 2026-12-29

### Added

- `scrapy blackbox diff` compares a page on which a field is empty with one that has it. It
  shows where the value was, what changed around it, and the likely cause.
- `scrapy blackbox slow` shows where the time of a crawl went, and what limits its speed.

## [0.3.0a1] - 2026-12-28

### Added

- `scrapy blackbox report` writes a recording as one HTML file that explains the crawl in a
  browser. `replay --html` adds the results of a replay.
- `BLACKBOX_REPORT` writes a report after each crawl, or only after one with failures. The
  metadata and rules can include or hide single requests with `report`.

### Fixed

- An FTP server that does not answer no longer keeps a spider from ending.
- An upload to a local folder is as private as the recording: only its owner can read it.
- `replay --watch` uses less processor time in projects with thousands of files.
- A complete export leaves out triggers and views, which only a manipulated file has.

## [0.2.0a2] - 2026-12-28

### Added

- `scrapy blackbox replay --watch` replays again each time you save the code.
- `scrapy blackbox export` writes a recording, or only some pages of it, to one file. The
  other commands read it with `--file`.
- `BLACKBOX_EXPORT_URI` uploads each recording at the end of the crawl, for example to S3.

## [0.2.0a1] - 2026-12-28

### Added

- `BLACKBOX_WATCH_FIELDS`: a warning if a field is suddenly empty that was filled in
  nearly all items of earlier runs. `scrapy blackbox accept` makes a run the new normal.
- `BLACKBOX_RULES` sets options by callback, URL, domain or tag.
- `inherit` in the metadata passes the options on to the requests of the callback.

### Changed

- If too many pages wait to be saved, those that failed keep their body longest.

### Fixed

- A replay no longer blames an optional selector for a problem that it did not cause.
- The message about the size limit no longer says that a small recording has 0 MB.

## [0.1.0a3] - 2026-12-28

Replay is available.

### Added

- `scrapy blackbox replay` runs the current callbacks on the saved pages without the
  network. It shows what is fixed, broken or changed, and which selectors matched
  nothing.
- A spider can prepare its state for a replay in `blackbox_replay_setup()`.
- `why` shows the command that replays the page.

### Changed

- Page objects that scrapy-poet passes to a callback are no longer saved with its
  arguments. They are made from the saved page.
- Requests that a callback awaits are saved with their fingerprint.

### Fixed

- The recorder could make Scrapy's HTTP cache return the page of another request. It
  happened for requests with `dont_filter=True` in projects whose fingerprints
  include something that a downloader middleware adds, such as a header.
- A page is no longer lost if its callback awaits `response.request` again.
- A page of a `CrawlSpider` rule without a callback is no longer a failure if it has no
  links.
- `why`, `runs`, `clean` and `show` also work if a spider cannot be imported.

## [0.1.0a2] - 2026-12-27

### Changed

- Names that end with a secret word, such as `session_token`, are now hidden in
  `meta`, callback arguments and headers.

### Fixed

- No recording was made if several spiders started at once in a project that had no
  `.scrapy` folder yet.
- The callbacks of the rules of a `CrawlSpider` are recorded with their own names.

## [0.1.0a1] - 2026-12-27

The first alpha. Replay is not available yet.

### Added

- `BLACKBOX_*` settings and `meta["blackbox"]` are checked.
- Secrets in URLs, `meta` and callback arguments are removed before saving.
- A recording holds every request with its parent, attempts and times, every page
  with the reasons why it failed, and every item with its result. The levels
  `none`, `failures`, `events` and `full` choose how much of that is saved.
- `scrapy blackbox why` explains what happened to a page, with the chain of
  requests that led to it. `scrapy blackbox show` prints the saved page or opens
  it in a browser.
- `scrapy blackbox runs` lists the recordings, and `scrapy blackbox clean` deletes
  old ones.
- A recording that becomes too large saves less and less, and failures the
  longest. Old runs are deleted when a new one starts, but the last run with good
  pages of each callback is kept.
- `meta`, dates, decimals, tuples and item objects are saved with their types.

[Unreleased]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.4.0a1...v0.4.1
[0.4.0a1]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.3.0a1...v0.4.0a1
[0.3.0a1]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.2.0a2...v0.3.0a1
[0.2.0a2]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.2.0a1...v0.2.0a2
[0.2.0a1]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.1.0a3...v0.2.0a1
[0.1.0a3]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.1.0a2...v0.1.0a3
[0.1.0a2]: https://github.com/DevSam7t3/scrapy-blackbox/compare/v0.1.0a1...v0.1.0a2
[0.1.0a1]: https://github.com/DevSam7t3/scrapy-blackbox/releases/tag/v0.1.0a1
