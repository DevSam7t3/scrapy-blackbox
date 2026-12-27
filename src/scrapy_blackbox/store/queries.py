"""Finds requests in a recording, and what belongs to them."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Any

Row = dict[str, Any]

# "?" is followed by "@" in ASCII, so these limits hold all URLs with a query.
SAME_WITHOUT_QUERY = "url = :base OR (url > :base || '?' AND url < :base || '@')"

# These continue the work of the request before them.
CONTINUES = "kind IN ('retry', 'redirect')"


class Recording:
    """Questions to one open recording."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def find(self, url: str) -> list[Row]:
        """Requests with this key, or else this URL, or else without its query."""
        base = url.partition("#")[0].partition("?")[0]
        for condition in ("key = :url", "url = :url", SAME_WITHOUT_QUERY):
            rows = self._rows(
                f"SELECT * FROM requests WHERE {condition} "
                "ORDER BY coalesce(t_yielded, t_scheduled)",
                url=url,
                base=base,
            )
            if rows:
                return rows
        return []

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
        """A request and the ones it continues, the first one first."""
        attempts = [request]
        while attempts[0]["kind"] in ("retry", "redirect"):
            parent = self.request(attempts[0]["parent_id"])
            if parent is None or parent in attempts:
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
        sql = f"SELECT * FROM items WHERE request_id = :id {order}"
        return self._rows(sql, id=request["id"])

    def errors(self, request: Row) -> list[Row]:
        sql = "SELECT * FROM errors WHERE request_id = :id ORDER BY id"
        return self._rows(sql, id=request["id"])

    def earlier_with_same_fingerprint(self, request: Row) -> Row | None:
        """The request that made this one a duplicate."""
        sql = """
            SELECT * FROM requests
            WHERE fingerprint = :fingerprint AND id != :id AND state != 'dropped'
                AND t_scheduled <= :t_scheduled
            ORDER BY t_scheduled
        """
        return self._row(sql, **request)

    def body(self, page: Row) -> bytes | None:
        """The compressed body of a page, if it is saved."""
        sql = "SELECT data FROM bodies WHERE hash = :body_hash"
        row = self._row(sql, body_hash=page["body_hash"])
        return None if row is None else row["data"]

    def _following(self, request: Row) -> Row | None:
        condition = CONTINUES
        if request["state"] == "yielded":
            # Another spider middleware replaced it.
            condition = "t_scheduled IS NOT NULL"
        sql = f"""
            SELECT * FROM requests WHERE parent_id = :id AND {condition}
            ORDER BY t_scheduled DESC, rowid DESC
        """
        return self._row(sql, id=request["id"])

    def _row(self, sql: str, **values: Any) -> Row | None:
        return next(self._iterate(f"{sql} LIMIT 1", values), None)

    def _rows(self, sql: str, **values: Any) -> list[Row]:
        return list(self._iterate(sql, values))

    def _iterate(self, sql: str, values: Row) -> Iterator[Row]:
        return map(dict, self._connection.execute(sql, values))
