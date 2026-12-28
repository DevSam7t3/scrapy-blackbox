"""The tables of a recording."""

from __future__ import annotations

from functools import cache

# Increase this when the tables change. It is saved in the file.
SCHEMA_VERSION = 1

# Request ids are larger than an SQLite integer, so they are text. Times named
# t_* are seconds since the start of the run.
TABLES: dict[str, dict[str, str]] = {
    "run": {
        "run_id": "TEXT PRIMARY KEY",
        "spider": "TEXT",
        "spider_class": "TEXT",
        "project": "TEXT",
        "started_at": "TEXT",
        "finished_at": "TEXT",
        "finish_reason": "TEXT",
        "scrapy_version": "TEXT",
        "python_version": "TEXT",
        "blackbox_version": "TEXT",
        "settings_json": "TEXT",
        "spider_args_json": "TEXT",
        "git_commit": "TEXT",
        "stats_json": "TEXT",
        # Callbacks with a good page whose body is saved.
        "good_callbacks_json": "TEXT",
        # How far the size limit was reached. See LimitStep.
        "limit_step": "INTEGER",
        "pid": "INTEGER",
        "hostname": "TEXT",
    },
    "requests": {
        "id": "TEXT PRIMARY KEY",
        "parent_id": "TEXT",
        "root_id": "TEXT",
        "url": "TEXT",
        "key": "TEXT",
        "fingerprint": "TEXT",
        "method": "TEXT",
        "callback": "TEXT",
        "errback": "TEXT",
        "kind": "TEXT",
        "attempt": "INTEGER",
        "depth": "INTEGER",
        "priority": "INTEGER",
        "tags_json": "TEXT",
        "note": "TEXT",
        # 1 or 0 if the project wants it in an HTML report, or not.
        "report": "INTEGER",
        "record_level": "TEXT",
        "state": "TEXT",
        "http_status": "INTEGER",
        "error_type": "TEXT",
        "error_text": "TEXT",
        # The next three are only saved if no response reached the spider.
        "headers_json": "TEXT",
        "meta_json": "TEXT",
        "cb_kwargs_json": "TEXT",
        "t_yielded": "REAL",
        "t_scheduled": "REAL",
        "t_reached": "REAL",
        # When its turn came. Missing if the download failed before the headers.
        "t_started": "REAL",
        "t_left": "REAL",
        "latency": "REAL",
        # Older parents were forgotten, because the chain was too long.
        "is_chain_cut": "INTEGER",
    },
    "pages": {
        "id": "INTEGER PRIMARY KEY",
        "request_id": "TEXT",
        "url": "TEXT",
        "status": "INTEGER",
        "headers_json": "TEXT",
        "encoding": "TEXT",
        "response_class": "TEXT",
        "body_hash": "TEXT",
        "body_size": "INTEGER",
        "body_state": "TEXT",
        # Missing if no callback ran, or if the level does not include inputs.
        "input_callback": "TEXT",
        "input_meta_json": "TEXT",
        "input_kwargs_json": "TEXT",
        "callback_ms": "REAL",
        "n_items": "INTEGER",
        "n_requests": "INTEGER",
        "reasons_json": "TEXT",
        "is_finished": "INTEGER",
        # Why the page cannot be replayed at all, if that is so.
        "replay_problem": "TEXT",
        # What a replay cannot restore exactly, and why. Never the values.
        "losses_json": "TEXT",
        "t_received": "REAL",
        "t_settled": "REAL",
    },
    "items": {
        "id": "INTEGER PRIMARY KEY",
        "page_id": "INTEGER",
        "request_id": "TEXT",
        "position": "INTEGER",
        "item_class": "TEXT",
        "data_json": "TEXT",
        # Only saved if the pipelines changed the item.
        "final_json": "TEXT",
        "outcome": "TEXT",
        "reason": "TEXT",
        "missing_json": "TEXT",
        "link": "TEXT",
        "pipeline_ms": "REAL",
    },
    "errors": {
        "id": "INTEGER PRIMARY KEY",
        "request_id": "TEXT",
        "page_id": "INTEGER",
        "stage": "TEXT",
        "type": "TEXT",
        "message": "TEXT",
        "traceback": "TEXT",
        "t": "REAL",
    },
    "field_stats": {
        "callback": "TEXT",
        "item_class": "TEXT",
        "field": "TEXT",
        "items": "INTEGER",
        "filled": "INTEGER",
    },
    "bodies": {
        "hash": "TEXT PRIMARY KEY",
        "original_size": "INTEGER",
        "data": "BLOB",
    },
}

INDEXES = {
    "requests": ("parent_id", "key", "url", "fingerprint"),
    "pages": ("request_id",),
    "items": ("page_id",),
}


# At most one row for each of these, so that newer counts replace older ones.
UNIQUE = {"field_stats": ("callback", "item_class", "field")}


def create_script(schema: str = "main") -> str:
    """The SQL that creates every table and index, in this database."""
    statements = [f"PRAGMA {schema}.user_version = {SCHEMA_VERSION}"]
    for table, columns in TABLES.items():
        definitions = ", ".join(f"{name} {kind}" for name, kind in columns.items())
        statements.append(f"CREATE TABLE {schema}.{table} ({definitions})")
    for table, names in INDEXES.items():
        statements += [
            f"CREATE INDEX {schema}.{table}_{n} ON {table} ({n})" for n in names
        ]
    for table, columns_of_key in UNIQUE.items():
        key = ", ".join(columns_of_key)
        statements.append(
            f"CREATE UNIQUE INDEX {schema}.{table}_key ON {table} ({key})"
        )
    return ";\n".join(statements)


@cache
def insert_statement(table: str) -> str:
    """The SQL that adds rows, or replaces rows with the same key.

    Its only value is JSON text: a list of rows, each a list in column order.
    """
    columns = TABLES[table]
    values = ", ".join(
        f"json_extract(value, '$[{number}]')" for number in range(len(columns))
    )
    return (
        f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) "
        f"SELECT {values} FROM json_each(?)"
    )
