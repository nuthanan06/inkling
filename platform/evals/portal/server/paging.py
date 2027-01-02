"""Reads a long result a page at a time, so that no single query holds the database for long."""

from server.db import db

PAGE = 100


def pages(view, columns, sort):
    """Every row of a view in the order of its `sort` column, one page of them at a time."""
    rows = db.fetch_all(f"SELECT {columns} FROM {view} ORDER BY {sort} LIMIT {PAGE}")
    while rows:
        yield from rows
        rows = db.fetch_all(
            f"SELECT {columns} FROM {view} WHERE {sort} > ? ORDER BY {sort} LIMIT {PAGE}", rows[-1][sort]
        )
