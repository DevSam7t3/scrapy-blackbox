# Empty fields and slow crawls

## Find out why a field is empty

A field is empty, and you do not know what changed on the site:

```sh
scrapy blackbox diff shop --field price
```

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

In the good page: div.product > p.price
                  "£9.50"
In the bad page:  div.product > p.cost
                  "£9.50"

What differs inside of div.product  (- good page, + bad page):
  div.product
    h1.name
-   p.price   <- here
+   p.cost   <- here

Suggestion: response.css(".cost::text").get()
  It finds a value in all 21 saved pages that were tried without it.
  In 20 it matches that of an earlier run.
```

- The bad page is the newest one of the run that lacks the field, or the one whose URL you
  give. Without `--field` it is a required field, or one that the run lost.
- The good page has the same item in an earlier run, or else another item of the same
  callback. On a list, only the part of the page around the item is compared. The last good
  pages are [never deleted](limits.md#disk-space), so there is one even if the site has been
  broken for weeks.
- The table also shows the headers `content-type`, `server`, `cf-mitigated` and
  `x-amzn-waf-action`, if they differ. Another `server` can mean that a protection
  answered instead of the site.
- It only sees pages that reached a callback. Scrapy drops answers such as 403 and 405 before
  that, unless the spider allows them with `handle_httpstatus_list`. For those, use
  [`why`](commands.md#why).
- It works with HTML, XML and JSON. Only tags, ids, classes and a few attributes such as
  `itemprop` are compared, and not the text.
- **The cause is likely, not certain.** If the pages do not show it, for example because the
  spider calculates the value, the answer is "unknown".

### The suggested selector

If the bad page has the value, `diff` looks for a selector that gets it, and tries it on up to
20 other items without the field and 20 with it. **A wrong suggestion is worse than none.** So
there is only one if

- it never finds a wrong value, as far as the right one is known from an earlier run or from
  the pages that still work,
- at least one known value proves that it is right, and
- it finds something for at least 80% of the items without the field.

It prefers names that say what an element is, such as `itemprop`, a class like `price-now`, or
the label of a table row. It avoids names that a tool seems to have made, such as `css-1x9k`,
or that only one product has, such as `price-123456`.

- On a list, the selector belongs in the loop over the items, so it starts with `item`.
- For JSON it suggests a path for `response.jmespath()`, but not inside of lists.
- If some pages still have the old form, it says so. Then keep the old selector for them.
- If only pages that still work prove it, it says that nobody knows the right values of the
  others. Then look closely at what `replay` finds.
- There is none for fields with a list or a dict, for the old price in a sale, or if the loop
  itself finds no items.

Put it in your spider, and check it with [`replay`](replay.md) on all saved pages. With `--json`,
`suggestion.code` is the line to copy.

### What the answers mean

| Likely cause | What the pages show |
|---|---|
| the selector | The value is in a new place |
| the code | A value is still at the same place |
| the page needs JavaScript now | The value is only inside of a script |
| the site has no such value here | The old place has another text, such as "Sold out" |
| the data is not on the page | The old place is empty or gone, and there is no new one |
| a check for robots | The header `cf-mitigated` or `x-amzn-waf-action` says that Cloudflare or AWS sent another page |
| another kind of page | An error, a login, a check for robots, or a rebuilt site |
| unknown | The pages do not show it |

## Find out what is slow

```sh
scrapy blackbox slow shop
```

```text
shop, run 20261227-091502-3f2a1c: 5 min 14 s

Likely bottleneck: the limits of the project, for 93% of the crawl. Requests were ready, but
had to wait for the download delay or for a free place.
This run had DOWNLOAD_DELAY=1, CONCURRENT_REQUESTS=16, CONCURRENT_REQUESTS_PER_DOMAIN=2.

Time of one request:
                        requests  median  95% below  in total
  in the queue          312       3 ms    6.1 s      5 min 2 s
  waiting for its turn  312       12.0 s  18.9 s     58 min 10 s
  server                312       313 ms  1.5 s      2 min 7 s
  callback              312       2 ms    3 ms       702 ms
  pipelines             312       < 1 ms  1 ms       91 ms
```

It divides the time of a crawl into stages, and names the one that
most likely limits it: the server, your own limits such as `DOWNLOAD_DELAY`, the callbacks
or the item pipelines. It also lists the slowest callbacks and domains, and the time lost to
retries.

- Times of pages overlap, so they do not add up to the time of the crawl. While a normal
  callback or pipeline runs, everything else waits. So a second in your code counts more
  than a second of one of many downloads.
- The time of an `async` callback includes what it awaits, except for downloads.
- If your code blocks, such as a pipeline or `start()` with `time.sleep()`, downloads seem to
  take longer too, since Scrapy only notices their end afterwards.
- It needs the level `events` or `full`. If a recording does not have all requests, it only
  shows the times of the saved ones, and names no bottleneck.
