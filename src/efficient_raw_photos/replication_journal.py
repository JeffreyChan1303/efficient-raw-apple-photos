"""Local progress for resumable archive replication."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Callable, Optional

from .model import SafetyError, canonical
from .s3 import UploadReceipt


class ReplicationJob:
    def __init__(self, db: sqlite3.Connection, owner: str, bucket: str, manifest_id: str):
        self.db = db
        self.target = canonical([owner, bucket, manifest_id]).decode()
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS replication_steps ("
                "target TEXT NOT NULL, step TEXT NOT NULL, attempts INTEGER NOT NULL, "
                "status TEXT NOT NULL, last_error TEXT, receipt BLOB, "
                "started_at TEXT NOT NULL, finished_at TEXT, PRIMARY KEY (target, step))"
            )

    def run(self, step: str,
            action: Callable[[Optional[UploadReceipt]], UploadReceipt]) -> UploadReceipt:
        key = (self.target, step)
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO replication_steps "
                "(target, step, attempts, status, started_at) "
                "VALUES (?, ?, 0, 'running', CURRENT_TIMESTAMP)", key,
            )
            self.db.execute(
                "UPDATE replication_steps SET attempts = attempts + 1, status = 'running', "
                "last_error = NULL, started_at = CURRENT_TIMESTAMP, finished_at = NULL "
                "WHERE target = ? AND step = ?", key,
            )
            (data,) = self.db.execute(
                "SELECT receipt FROM replication_steps WHERE target = ? AND step = ?", key,
            ).fetchone()
        try:
            try:
                previous = UploadReceipt(**json.loads(data)) if data is not None else None
            except (TypeError, ValueError) as exc:
                raise SafetyError("Invalid replication receipt in journal") from exc
            receipt = action(previous)
        except Exception as exc:
            # Exception messages can contain private paths or request details.
            with self.db:
                self.db.execute(
                    "UPDATE replication_steps SET status = 'failed', last_error = ?, "
                    "finished_at = CURRENT_TIMESTAMP WHERE target = ? AND step = ?",
                    (type(exc).__name__, *key),
                )
            raise
        with self.db:
            self.db.execute(
                "UPDATE replication_steps SET status = 'verified', receipt = ?, "
                "finished_at = CURRENT_TIMESTAMP WHERE target = ? AND step = ?",
                (canonical(asdict(receipt)), *key),
            )
        return receipt
