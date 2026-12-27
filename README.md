# scrapy-blackbox

A flight recorder for [Scrapy](https://scrapy.org) spiders. It will record what
happened in a crawl, so you can replay your parsing code offline and find out
why an item is missing.

> **Status: early development.** There is no release yet. A first, thin
> version can record pages and replay their callbacks, but it has no commands.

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

Recordings will contain page bodies, which can include personal or private
data. Do not commit recordings to Git.

## Contributing

Bug reports, ideas and pull requests are welcome. Start with
[CONTRIBUTING.md](CONTRIBUTING.md), and please follow the
[Code of Conduct](CODE_OF_CONDUCT.md). To report a vulnerability, see
[SECURITY.md](SECURITY.md).

## Licence

[MIT](LICENSE)
