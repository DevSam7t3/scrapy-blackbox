# Contributing

Thank you for helping. Bug reports, documentation fixes, tests and code are all
welcome.

## Reporting a bug or suggesting a feature

Search the existing issues first, then open a new one using a template. For
bugs, include your Python and Scrapy versions and the smallest spider that shows
the problem. Remove passwords, cookies and private data before posting.

For a larger change, open an issue before writing code so we can agree on the
approach.

## Setting up

You need Python 3.11 or later and pip 25.1 or later.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install --prefer-binary --group dev
```

If pip tries to compile `cryptography` (this happens on Intel Macs), add
`--only-binary cryptography` to the last command.

## Checks

Run these before opening a pull request. CI runs the same ones.

```sh
pytest
ruff check .
ruff format --check .
mypy
```

## Guidelines

- Tests must not use the internet. Use the local server in `tests/`.
- The tests in `tests/scrapy_facts/` check Scrapy and related libraries, not this
  project. If one fails on a new Scrapy version, an assumption of the design has
  changed.
- Prefer clear names over comments. Use comments to explain why.
- Keep each pull request to one change, with a test, and add user-visible
  changes to [CHANGELOG.md](CHANGELOG.md).
