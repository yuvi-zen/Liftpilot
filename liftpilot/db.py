"""SQLite access: connection, schema initialisation and explicit transactions."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class Database:
    """Thin wrapper that owns one autocommit connection and offers `with db.tx():` transactions.

    Transactions nest through SAVEPOINTs, so a memory write that calls another memory write is still atomic.
    """

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=15)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
        self._depth = 0

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        self._ensure_column("profile_versions", "split", "TEXT NOT NULL DEFAULT 'auto'")
        self._ensure_column("plan_items", "day_label", "TEXT NOT NULL DEFAULT ''")

    def _ensure_column(self, table: str, column: str, ddl: str) -> None:
        cols = {r["name"] for r in self.all(f"PRAGMA table_info({table})")}
        if column not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    @property
    def in_tx(self) -> bool:
        return self._depth > 0

    @contextmanager
    def tx(self):
        if self._depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        else:
            self.conn.execute(f"SAVEPOINT sp{self._depth}")
        self._depth += 1
        try:
            yield self.conn
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("ROLLBACK")
            else:
                self.conn.execute(f"ROLLBACK TO sp{self._depth}")
                self.conn.execute(f"RELEASE sp{self._depth}")
            raise
        else:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("COMMIT")
            else:
                self.conn.execute(f"RELEASE sp{self._depth}")

    def execute(self, sql: str, params: tuple | list = ()):
        return self.conn.execute(sql, params)

    def one(self, sql: str, params: tuple | list = ()):
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | list = ()):
        return self.conn.execute(sql, params).fetchall()

    def close(self) -> None:
        self.conn.close()
