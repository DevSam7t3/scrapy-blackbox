"""Finds requests in a recording, and what belongs to them."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Any

from scrapy_blackbox.outcomes import Kind, State

Row = dict[str, Any]

# The characters after "#" and "?" in ASCII. A range of text can use the index.
SAME_WITHOUT_FRAGMENT = "url = :url OR (url > :url || '#' AND url < :url || '$')"
SAME_WITHOUT_QUERY = (
    f"{SAME_WITHOUT_FRAGMENT} OR (url > :url || '?' AND url < :url || '@')"
)


class Recording:
    """Questions to one open recording."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def find(self, spellings: list[str]) -> tuple[list[Row], bool]:
        """The requests that fit a URL best, the first one first.

        ``spellings`` are several ways to write the same URL. A key comes first,
        then the exact URL, then the URL without its fragment, and then also
        without its query. Only then the second value is False, because these can
        be other pages.
        """
        for condition in ("key = :url", "url = :url"):
            for url in spellings:
                if rows := self._find(condition, url):
                    return rows, True
        without_fragment = [url.partition("#")[0] for url in spellings]
        for url in without_fragment:
            if rows := self._find(SAME_WITHOUT_FRAGMENT, url):
                return rows, True
        for url in without_fragment:
            if rows := self._find(SAME_WITHOUT_QUERY, url.partition("?")[0]):
                return rows, False
        return [], False

    def request(self, request_id: str | None) -> Row | None:
        return self._row("SELECT * FROM requests WHERE id = :id", id=request_id)

    def last_attempt(self, request: Row) -> Row:
        """Follow retries, redirects and replacements to the last request."""
        seen = {request["id"]}
        while (following := self._following(request)) and following["id"] not in seen:
            request = following
            seen.add(request["id"])
        return request

    def attempts(self, request: Row) -> list[Row]:
        """The requests that this one continues, the first one first, and itself."""
        attempts = [request]
        while (parent := self.request(attempts[0]["parent_id"])) is not None:
            if not _can_continue(parent, attempts[0]):
                break
            following = self._following(parent) or {}
            if following.get("id") != attempts[0]["id"] or parent in attempts:
                break
            attempts.insert(0, parent)
        return attempts

    def page(self, request: Row) -> Row | None:
        sql = "SELECT * FROM pages WHERE request_id = :id ORDER BY id DESC"
        return self._row(sql, id=request["id"])

    def items(self, request: Row, page: Row | None) -> list[Row]:
        """The items in the order of the callback. Those of middlewares are last."""
        order = "ORDER BY position IS NULL, position, id"
        if page is not None:
            sql = f"SELECT * FROM items WHERE page_id = :id {order}"
            return self._rows(sql, id=page["id"])
        # The first condition can use an index.
        sql = f"SELECT * FROM items WHERE page_id IS NULL AND request_id = :id {order}"
        return self._rows(sql, id=request["id"])

    def errors(self, request: Row) -> list[Row]:
        sql = "SELECT * FROM errors WHERE request_id = :id ORDER BY id"
        return self._rows(sql, id=request["id"])

    def earlier_with_same_fingerprint(self, request: Row) -> Row | None:
        """The request that made this one a duplicate."""
        # A request that robots.txt blocked is dropped too, but the scheduler
        # knew it. Those have an error.
        sql = """
            SELECT * FROM requests
            WHERE fingerprint = :fingerprint AND id != :id
                AND (state != 'dropped' OR error_type IS NOT NULL)
                AND t_scheduled <= :t_scheduled
            ORDER BY t_scheduled
        """
        return self._row(sql, **request)

    def body(self, page: Row) -> bytes | None:
        """The compressed body of a page, if it is saved."""
        sql = "SELECT data FROM bodies WHERE hash = :body_hash"
        row = self._row(sql, body_hash=page["body_hash"])
        return None if row is None else row["data"]

    def count(self, table: str) -> int:
        row = self._row(f"SELECT COUNT(*) AS n FROM {table}")
        return 0 if row is None else int(row["n"])

    def _find(self, condition: str, url: str) -> list[Row]:
        sql = f"""
            SELECT * FROM requests WHERE {condition}
            ORDER BY coalesce(t_yielded, t_scheduled)
        """
        return self._rows(sql, url=url)

    def _following(self, request: Row) -> Row | None:
        """The request that continues another one."""
        kinds = [Kind.RETRY, Kind.REDIRECT]
        if request["state"] == State.YIELDED:
            # Another spider middleware replaced it.
            kinds.append(Kind.CALLBACK)
        elif request["state"] == State.DONE and self.page(request) is None:
            # A downloader middleware sent another request instead, for example
            # through a proxy service.
            kinds.append(Kind.OTHER)
        names = ", ".join(f"'{kind}'" for kind in kinds)
        sql = f"""
            SELECT * FROM requests WHERE parent_id = :id AND kind IN ({names})
            ORDER BY coalesce(t_scheduled, t_reached, t_yielded) DESC
        """
        return self._row(sql, id=request["id"])

    def _row(self, sql: str, **values: Any) -> Row | None:
        return next(self._iterate(f"{sql} LIMIT 1", values), None)

    def _rows(self, sql: str, **values: Any) -> list[Row]:
        return list(self._iterate(sql, values))

    def _iterate(self, sql: str, values: Row) -> Iterator[Row]:
        return map(dict, self._connection.execute(sql, values))


def _can_continue(earlier: Row, later: Row) -> bool:
    """A quick look, because a page can have thousands of requests after it.

    See ``Recording._following`` for the reasons.
    """
    if later["kind"] in (Kind.RETRY, Kind.REDIRECT):
        return True
    states = {Kind.CALLBACK: State.YIELDED, Kind.OTHER: State.DONE}
    return bool(states.get(later["kind"]) == earlier["state"])
