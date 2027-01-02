"""The portal's database: SQLite, in the file PORTAL_DB names."""

import os
import sqlite3
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")


class Database:
    def __init__(self):
        self.connection = None

    def connect(self, path=None):
        self.connection = sqlite3.connect(path or os.environ.get("PORTAL_DB", "portal.db"))
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(SCHEMA.read_text())

    def fetch_all(self, sql, *args):
        return [dict(row) for row in self._run(sql, args)]

    def fetch_one(self, sql, *args):
        row = self._run(sql, args).fetchone()
        return dict(row) if row else None

    def execute(self, sql, *args):
        self._run(sql, args)
        self.connection.commit()

    def _run(self, sql, args):
        if self.connection is None:
            self.connect()
        # A list fills `IN (?)`: one placeholder for each item.
        first, *rest = sql.split("?")
        values = []
        for arg, text in zip(args, rest, strict=True):
            items = list(arg) if isinstance(arg, (list, tuple)) else [arg]
            first += ", ".join("?" * len(items)) + text
            values += items
        return self.connection.execute(first, values)


db = Database()
