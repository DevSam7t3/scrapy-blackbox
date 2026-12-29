# Commands

All commands start with `scrapy blackbox`, and run in the folder of your project.

| Command | What it does |
|---|---|
| [`why`](#why) | Explains what happened to a page |
| [`show`](#show) | Prints a saved page, or opens it in the browser |
| [`replay`](#replay) | Runs your current code on the saved pages |
| [`diff`](#diff) | Compares a page without a field with one that has it |
| [`slow`](#slow) | Shows what limits the speed of a crawl |
| [`report`](#report) | Writes a page that shows the crawl in the browser |
| [`accept`](#accept) | Tells the recorder that a changed site is right |
| [`export`](#export) | Writes a recording to one file for another computer |
| [`runs`](#runs) | Lists the recordings |
| [`clean`](#clean) | Deletes old recordings |

## Common options

| Option | Meaning |
|---|---|
| `--run ID` | Use this run and not the newest. The start of the id is enough. Not for `runs` and `clean` |
| `--file FILE` | Read this one recording, such as an export. Not for `clean` and `accept` |
| `--dir FOLDER` | The folder with the recordings, if a spider sets `BLACKBOX_DIR` itself |
| `--json` | Print JSON for other programs |
| `-o FILE`, `--output FILE` | Where `export`, `report` and `replay --html` write. A file that exists is never replaced |

The exit code is 0 if all is well, 1 if `why`, `replay` or `diff` found a problem, and 2 if
there was nothing to work with or the command was wrong. A page that fails as in the crawl is a problem too.

```sh
scrapy blackbox why shop https://shop.example/p/123 --run 20261227 --json
```

## why

Explains what happened to a page: whether it was requested, how the spider got there, what
the callback yielded, and what became of the items.

```sh
scrapy blackbox why shop https://shop.example/p/123
```

It follows retries and redirects. A page is also found by its `key`, or without its query.
If several requests fit, it lists them, and you choose one with `--request ID`. If the
recording does not say what happened, `why` says so.

## show

```sh
scrapy blackbox show shop https://shop.example/p/123              # print it
scrapy blackbox show shop https://shop.example/p/123 > page.html  # save it
scrapy blackbox show shop https://shop.example/p/123 --open       # look at it
```

`--open` displays the page without its scripts, images and external styles, because a saved
page comes from somebody else's website. The file that it opens stays in the temporary
folder of your computer.

## replay

```sh
scrapy blackbox replay shop                  # all saved pages
scrapy blackbox replay shop --failed         # only those that failed
scrapy blackbox replay shop --field price    # compare only this field
scrapy blackbox replay shop --watch          # again each time you save the code
scrapy blackbox replay shop --html --open    # with a report in the browser
```

| Option | Meaning |
|---|---|
| `--url`, `--request`, `--callback`, `--tag`, `--failed` | Only these pages |
| `--limit N` | At most N pages, failed ones first |
| `--field NAME` | Compare only this field of the items |
| `-a NAME=VALUE` | Replace an argument of the recorded spider |
| `--watch` | Replay again each time you save the code |
| `--html` | Also write a report, as `<run>-replay.html` next to the recording or with `-o` |
| `--no-spider-middlewares` | Without the spider middlewares of your project |
| `--no-selectors` | Do not look for selectors that match nothing, which is a little quicker |

See [Replay](replay.md).

## diff

```sh
scrapy blackbox diff shop --field price
scrapy blackbox diff shop https://shop.example/p/123 --field price
```

See [Empty fields and slow crawls](diff-and-slow.md).

## slow

```sh
scrapy blackbox slow shop
```

See [Empty fields and slow crawls](diff-and-slow.md#find-out-what-is-slow).

## report

```sh
scrapy blackbox report shop --open
scrapy blackbox report shop --failed --no-bodies -o failures.html
```

Without `-o` the file is `<run>.html` next to the recording. `--url`, `--callback`, `--tag`,
`--failed` and `--limit` choose pages, and `--no-bodies` leaves the saved pages out. See
[HTML report](report.md).

## accept

If a site changed, and a field is rightly empty or there are rightly fewer items now, this
makes the newest run the new normal for [warnings](field-warnings.md):

```sh
scrapy blackbox accept shop
```

## export

```sh
scrapy blackbox export shop --failed -o failed.db
```

Without `-o` the file is in the current folder. `--url`, `--callback`, `--tag`, `--failed` and
`--limit` choose pages. See
[Recordings from a server](servers.md).

## runs

```sh
scrapy blackbox runs        # of all spiders
scrapy blackbox runs shop   # of one
```

```text
SPIDER  RUN                     STATUS    TIME     PAGES  FAILURES  ITEMS  SIZE    NOTES
shop    20261227-091502-3f2a1c  finished  0:04:10  312    42        311    18 MB
shop    20261220-090114-a81f07  finished  0:04:02  312    0         312    17 MB   protected
```

`protected` runs have the last good pages of a callback, or show what is normal. See
[Limits](limits.md#disk-space).

## clean

Old runs are deleted when a new one starts. To do it by hand:

```sh
scrapy blackbox clean shop         # show what can be deleted
scrapy blackbox clean shop --yes   # delete it
```

`clean --all --yes` also deletes protected runs, of every spider if you name none. A run that
is still being recorded is never deleted.
