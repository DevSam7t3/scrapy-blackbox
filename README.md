<p align="center">
  <a href="https://github.com/DevSam7t3/scrapy-blackbox"><img alt="scrapy-blackbox: a flight recorder for Scrapy spiders" src="https://shieldcn.dev/header/glow.svg?title=scrapy-blackbox&amp;subtitle=A+flight+recorder+for+Scrapy+spiders&amp;logo=lu:Plane&amp;theme=orange&amp;mode=dark" /></a>
</p>

<p align="center"><strong>Your spider lost a field. See the page that did it.</strong></p>

<p align="center">
  <a href="https://github.com/DevSam7t3/scrapy-blackbox/actions/workflows/ci.yml"><img alt="Tests" src="https://shieldcn.dev/github/DevSam7t3/scrapy-blackbox/ci.svg?theme=zinc&amp;split=true&amp;logo=github" /></a>
  <a href="https://pypi.org/project/scrapy-blackbox/"><img alt="Version on PyPI" src="https://shieldcn.dev/pypi/scrapy-blackbox.svg?split=true" /></a>
  <a href="https://pypi.org/project/scrapy-blackbox/"><img alt="Python 3.11 or later" src="https://shieldcn.dev/pypi/python/scrapy-blackbox.svg?split=true" /></a>
  <a href="https://pepy.tech/projects/scrapy-blackbox"><img alt="Downloads from PyPI, including mirrors" src="https://shieldcn.dev/badge/dynamic/json.svg?url=https%3A%2F%2Fimg.shields.io%2Fpepy%2Fdt%2Fscrapy-blackbox.json&amp;query=%24.value&amp;label=downloads&amp;split=true" /></a>
  <a href="https://scrapy.org"><img alt="Scrapy 2.20 or later" src="https://shieldcn.dev/badge/scrapy-2.20%2B-3f3f46.svg?split=true&amp;logo=scrapy" /></a>
  <a href="https://github.com/DevSam7t3/scrapy-blackbox/blob/main/LICENSE"><img alt="MIT license" src="https://shieldcn.dev/github/license/DevSam7t3/scrapy-blackbox.svg?split=true" /></a>
</p>

When a site changes its HTML, a spider often keeps running and quietly returns empty fields.
By the time you notice, the page that broke it is gone. `scrapy-blackbox` keeps that page and
the way the spider got there. Then it runs your repaired code on the saved pages, without the
network.

<p align="center">
  <a href="https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/getting-started.md">Getting started</a> ·
  <a href="https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/commands.md">Commands</a> ·
  <a href="https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/settings.md">Settings</a> ·
  <a href="https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/report.md">HTML report</a> ·
  <a href="https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/README.md">All documentation</a>
</p>

<p align="center">
  <img alt="Demo: a crawl finishes, but every price is None. scrapy blackbox diff shows that the class price_color became price-now, and suggests a new selector. After one changed line, scrapy blackbox replay says that 11 pages are fixed." src="https://raw.githubusercontent.com/DevSam7t3/scrapy-blackbox/main/docs/images/demo.gif" width="880" />
</p>

<p align="center"><sub>Real output, shortened. The redesign was simulated on a practice shop.</sub></p>

---

## Install

```sh
pip install scrapy-blackbox
```

Requires **Python 3.11+** and **Scrapy 2.20+**.

---

## Quick start

In the `settings.py` of your project, replace `ADDONS = {}` or add:

```python
ADDONS = {"scrapy_blackbox.Addon": 500}
BLACKBOX_ENABLED = True
BLACKBOX_REQUIRED_FIELDS = {"*": ["name", "price"]}  # must never be empty
```

Crawl as always, and ask what went wrong:

```sh
scrapy crawl shop
scrapy blackbox report shop --open
```

<p align="center">
  <img alt="A report: 60 of 63 pages need attention, because the price is empty. After the last change of the code, all 60 are fixed." src="https://raw.githubusercontent.com/DevSam7t3/scrapy-blackbox/main/docs/images/report-overview.png" width="880" />
</p>

Repair the selector, and try it on the pages that failed:

```sh
scrapy blackbox replay shop --failed
```

```text
Replayed 41 pages of shop, run 20261227-091502-3f2a1c
  fixed  41

fixed: 41 pages, parse_product: "price" has a value now
  https://shop.example/p/123
  https://shop.example/p/124
  https://shop.example/p/125
  ... and 38 more
    price: (empty) -> 9.50
```

---

## Ask the recording

| Question | Command |
|---|---|
| What happened to this page? | `scrapy blackbox why shop https://shop.example/p/123` |
| Why is the price empty? | `scrapy blackbox diff shop --field price` |
| Does my repair work on all saved pages? | `scrapy blackbox replay shop` |
| Does it still work while I write? | `scrapy blackbox replay shop --watch` |
| What went wrong in the whole crawl? | `scrapy blackbox report shop --open` |
| What makes the crawl slow? | `scrapy blackbox slow shop` |

<details>
<summary><strong>Example: why is the price empty, and which selector works now?</strong></summary>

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

What differs inside of div.product  (- good page, + bad page):
  div.product
    h1.name
-   p.price   <- here
+   p.cost   <- here

Suggestion: response.css(".cost::text").get()
  It finds a value in all 21 saved pages that were tried without it.
  In 20 it matches that of an earlier run.
```

</details>

It also **warns you by itself**: if a field that earlier runs nearly always had is suddenly
empty, or if there are far fewer items than before, the crawl ends with a
[warning](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/field-warnings.md).

---

## Before you use it

- **Recordings are private.** They hold the pages and items that you scrape. Secrets such as
  cookies and tokens are removed by name, which has
  [limits](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/privacy.md). Add
  `.scrapy/` to your `.gitignore`.
- **A replay blocks the network** for Python code, but not for libraries written in C, such as
  curl. It also
  [cannot repeat everything](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/replay.md#what-a-replay-cannot-do).
- **It costs a little:** 1 to 4 ms of processor time for each page. See
  [Limits](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/limits.md).
- **Before version 1.0,** settings and commands can still change. The
  [changelog](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/CHANGELOG.md) says so
  when they do.

---

## Documentation

| Topic | Pages |
|---|---|
| Start | [Getting started](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/getting-started.md) · [Commands](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/commands.md) |
| Repair | [Replay](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/replay.md) · [Empty fields and slow crawls](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/diff-and-slow.md) · [HTML report](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/report.md) |
| Automate | [Warnings](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/field-warnings.md) · [Recordings from a server](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/servers.md) |
| Configure | [Settings](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/settings.md) · [Rules and metadata](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/rules-and-metadata.md) |
| Good to know | [Privacy](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/privacy.md) · [Limits](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/docs/limits.md) |

---

## Contributing

Bug reports, ideas and pull requests are welcome. See
[CONTRIBUTING.md](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/CONTRIBUTING.md) and
the [Code of Conduct](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/CODE_OF_CONDUCT.md).
To report a vulnerability, see
[SECURITY.md](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/SECURITY.md).

## License

MIT. See [LICENSE](https://github.com/DevSam7t3/scrapy-blackbox/blob/main/LICENSE).
