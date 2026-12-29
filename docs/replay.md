# Replay

A replay calls the callbacks of your current code with the saved pages, and compares
their items and the requests that they follow with those of the crawl. `start()`, the
pipelines and the downloads do not run. Your spider middlewares do.

| Result | Meaning |
|---|---|
| `same` | No difference. The order of items and requests does not matter |
| `fixed` | A value or an item was missing, or there was an error. Now all is well, and nothing else is different |
| `broken` | A field, an item or a followed request is lost, or there is a new error |
| `changed` | Another difference, such as another price, or a page that still fails in another way |
| `uncertain` | A difference, but the callback used something that is not in the recording |
| `cannot replay` | The reason is shown, such as a request that the callback awaits for the first time |

Choose pages with `--url`, `--request`, `--callback`, `--tag` or `--failed`. `--limit N`
replays at most N of them. `--field price` compares only that field, and fields in
`BLACKBOX_IGNORE_FIELDS` never count. The spider gets the `-a` arguments of the crawl,
which you can replace with `-a`.

## While you write a spider

Record a few pages once, and then let the replay run again each time you save a file:

```sh
scrapy crawl shop -s BLACKBOX_ENABLED=1 -s BLACKBOX_BODY=all -s CLOSESPIDER_PAGECOUNT=20
scrapy blackbox replay shop --watch
```

```text
14:02:11  20 pages: 18 same, 2 broken  (1.4 s)
  now broken: 2 pages, parse_product: "price" is empty now
    https://shop.example/p/123
    https://shop.example/p/124
  matched nothing:
    shop/spiders/shop.py:13  .price-old::text  2 of 18 pages of parse_product
```

It replays 20 pages, failed ones first, unless you give another `--limit`. After the first
time it shows only which results are different, and the selectors that still match nothing.
A mistake in the code is shown, and it goes on watching. It watches the Python files in the
folder of `scrapy.cfg`, except in hidden folders, and those that the spider loads from
elsewhere. It keeps using the same recording until you start it again.

## A spider that prepares something

If your `start()` prepares something that callbacks need, give the spider a method that
does the same. It can be `async`:

```python
def blackbox_replay_setup(self):
    self.currency = "EUR"
```

## Safety

- **Only replay recordings that you trust.** They choose which methods of the spider
  are called, and with which arguments.
- Connections made by Python code are blocked and listed. Libraries written in C, such
  as curl and some database drivers, can still connect.
- Your spider's own code runs, also `closed()`. It can check the setting
  `BLACKBOX_REPLAY`.

## What a replay cannot do

- It cannot make new downloads. A page is `cannot replay` if its callback awaits a request
  that is not in the recording.
- A page that an errback handled, such as a 404 page, is not replayed.
- State that callbacks build up, such as a set of seen products, can differ, because
  only the saved pages are replayed.
- If a script started the crawl, its spider arguments are not saved. Pass them with `-a`.
- Followed requests are compared by method, URL, body and callback, but not by their
  `meta`, `cb_kwargs` or headers.
- A value that is different in every run, such as `list(set(...))` or the current time,
  is `changed`. Put its field in `BLACKBOX_IGNORE_FIELDS`.
- Selectors are found in calls of `css()` and `xpath()`. `re()` alone, `jmespath`, JSON,
  link extractors, code in Twisted threads and the declarative fields of web-poet are
  not tracked.
- Page objects of scrapy-poet work. An item that a page object builds with a second
  download, before the callback starts, cannot be replayed.
