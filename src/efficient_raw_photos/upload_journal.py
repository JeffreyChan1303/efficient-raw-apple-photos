"""Durable state and interprocess locking for uploads and archive replication."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import ContextManager, Iterator, Optional

from .state_db import locked_state


class UploadJournal:
    """Keep this database in an existing private, local state directory."""

    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        with locked_state(self.path, ".lock", "Another process is using the upload journal") as db:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS uploads "
                           "(target TEXT PRIMARY KEY, upload_id TEXT NOT NULL)")
            yield db

    def replication_session(self) -> ContextManager[sqlite3.Connection]:
        # Replication can hold this lock while a multipart step takes its own lock.
        return locked_state(self.path, ".replication.lock",
                            "Another process is using the replication journal")

    @staticmethod
    def get(db: sqlite3.Connection, target: str) -> Optional[str]:
        row = db.execute("SELECT upload_id FROM uploads WHERE target = ?", (target,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def save(db: sqlite3.Connection, target: str, upload_id: str) -> None:
        with db:
            db.execute("INSERT INTO uploads VALUES (?, ?)", (target, upload_id))

    @staticmethod
    def clear(db: sqlite3.Connection, target: str) -> None:
        with db:
            db.execute("DELETE FROM uploads WHERE target = ?", (target,))
