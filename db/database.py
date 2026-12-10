"""Database manager with explicit serializable BEGIN IMMEDIATE transactions."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from peerquad.config import DB_PATH
from peerquad.db.schema import READ_ONLY_VIEWS_SQL, SCHEMA_SQL


class PeerQuadDB:
    """Thread-safe SQLite database wrapper enforcing serializable write transactions."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,  # explicit transaction control
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_SQL)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(loan_requests)").fetchall()}
            if "installment_count" not in cols:
                conn.execute(
                    "ALTER TABLE loan_requests ADD COLUMN installment_count INTEGER NOT NULL DEFAULT 1"
                )
            conn.executescript(READ_ONLY_VIEWS_SQL)
        finally:
            conn.close()

    @contextmanager
    def serializable_tx(self) -> Iterator[sqlite3.Connection]:
        """Execute block inside an atomic serializable transaction (BEGIN IMMEDIATE)."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        """Read-only helper connection."""
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()
