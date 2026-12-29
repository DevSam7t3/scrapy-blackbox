# Getting started

You need Python 3.11 or later and Scrapy 2.20 or later.

```sh
pip install scrapy-blackbox
```

If pip tries to compile `cryptography` (this happens on Intel Macs), add
`--only-binary cryptography`.

## Repair a broken spider

1. Add the add-on to the `settings.py` of your project. If it has a line
   `ADDONS = {}` already, replace that one:

   ```python
   ADDONS = {"scrapy_blackbox.Addon": 500}
   BLACKBOX_REQUIRED_FIELDS = {"*": ["name", "price"]}
   ```

   The second line names the fields of your items that must never be empty. Without it, a
   page with an empty price counts as good.

2. Record a crawl. Nothing is recorded until you enable it:

   ```sh
   scrapy crawl shop -s BLACKBOX_ENABLED=1
   ```

   At its end the log says `Saved the recording ...`. If it does not, the add-on is not
   active.

3. Ask what happened to a page:

   ```sh
   scrapy blackbox why shop https://shop.example/p/123
   ```

   ```text
   https://shop.example/p/123
   Result: item yielded, but "price" is empty

     start     /catalog         200  parse          48 requests
     callback  /catalog?page=2  200  parse          48 requests
     callback  /p/123           200  parse_product  1 item

   Item 1 (ProductItem): scraped
     missing: price
     name = Relay
     price = (empty)

   Body: saved (142 KB)
   Replay: scrapy blackbox replay shop --url https://shop.example/p/123
   ```

4. Repair the code, and run it on the saved pages:

   ```sh
   scrapy blackbox replay shop
   ```

   ```text
   Replayed 62 pages of shop, run 20261227-091502-3f2a1c
     same   20
     fixed  41
     broken  1
   Note: 250 more pages cannot be replayed, because the recording does not have the body or the input that they need.

   broken: 1 page, parse_product: "name" is empty now
     https://shop.example/p/987
       name: Relay -> (empty)

   fixed: 41 pages, parse_product: "price" has a value now
     https://shop.example/p/123
     https://shop.example/p/124
     https://shop.example/p/125
     ... and 38 more
       price: (empty) -> 9.50

   Selectors that matched nothing on pages with a problem:
     shop/spiders/shop.py:13  h1.title::text  1 of 62 pages of parse_product
   ```

   Most good pages are not saved, so the others cannot be replayed. To keep every page, set
   `BLACKBOX_BODY = "all"`.

`"*"` stands for every class of items. To say it for each class, use its name, and `"dict"`
for items that are a `dict`:

```python
BLACKBOX_REQUIRED_FIELDS = {"ProductItem": ["name", "price"], "dict": ["url"]}
```

The recorder also learns by itself which fields are normally filled, and how many items there
are. See [Warnings](field-warnings.md).

## What is recorded

By default, everything except the pages of most good requests: each request with its
result, the items, the errors, the page of every failure, the first 20 good pages of each
callback, and a sample of the rest. See [Settings](settings.md) to change that, and
[Privacy](privacy.md) before you share a recording.

Each run is one file in `.scrapy/blackbox/<spider>/`. **Add `.scrapy/` to your
`.gitignore`.**

To record every crawl, turn it on in `settings.py`:

```python
BLACKBOX_ENABLED = True
```
