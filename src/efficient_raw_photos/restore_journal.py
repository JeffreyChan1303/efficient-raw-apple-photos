"""Persistent restore requests, status observations, and verification evidence."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional, Tuple

from .model import Resource
from .state_db import locked_state


@dataclass(frozen=True)
class RestoreEvent:
    status: str
    observed_at: str
    bucket_owner: Optional[str]
    bucket: Optional[str]
    version_id: Optional[str]
    error_type: Optional[str]


class RestoreAttempt:
    def __init__(self, db: sqlite3.Connection, resource: Resource, destination: Path):
        self.db = db
        self.key = (str(destination.absolute()), resource.sha256, resource.size)

    def append(self, status: str, *, owner: Optional[str] = None,
               bucket: Optional[str] = None, version: Optional[str] = None,
               error_type: Optional[str] = None) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO restore_events "
                "(destination, sha256, size, status, bucket_owner, bucket, version_id, error_type) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (*self.key, status, owner, bucket, version, error_type),
            )

    def events(self) -> Tuple[RestoreEvent, ...]:
        rows = self.db.execute(
            "SELECT status, observed_at, bucket_owner, bucket, version_id, error_type "
            "FROM restore_events WHERE destination = ? AND sha256 = ? AND size = ? ORDER BY id",
            self.key,
        )
        return tuple(RestoreEvent(*row) for row in rows)

    def had_publication_attempt(self) -> bool:
        return self.db.execute(
            "SELECT 1 FROM restore_events WHERE destination = ? AND sha256 = ? AND size = ? "
            "AND status = 'publishing' LIMIT 1", self.key,
        ).fetchone() is not None


class RestoreJournal:
    """Keep the database in an existing private local directory."""

    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def attempt(self, resource: Resource, destination: Path) -> Iterator[RestoreAttempt]:
        with locked_state(self.path, ".restore.lock",
                          "Another process is using the restore journal") as db:
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS restore_events ("
                    "id INTEGER PRIMARY KEY, destination TEXT NOT NULL, sha256 TEXT NOT NULL, "
                    "size INTEGER NOT NULL, status TEXT NOT NULL, bucket_owner TEXT, bucket TEXT, "
                    "version_id TEXT, error_type TEXT, "
                    "observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
                )
                db.execute(
                    "CREATE INDEX IF NOT EXISTS restore_events_destination "
                    "ON restore_events (destination, sha256, size, id)"
                )
            yield RestoreAttempt(db, resource, destination)

    def events(self, resource: Resource, destination: Path) -> Tuple[RestoreEvent, ...]:
        with self.attempt(resource, destination) as attempt:
            return attempt.events()
