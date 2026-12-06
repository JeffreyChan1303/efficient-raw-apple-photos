"""Locked, durable SQLite connections for private local journals."""
from __future__ import annotations

import fcntl
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

from .model import SafetyError


@contextmanager
def locked_state(path: Path, lock_suffix: str, busy_message: str) -> Iterator[sqlite3.Connection]:
    lock_path = path.with_name(path.name + lock_suffix)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SafetyError(busy_message) from exc
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA fullfsync=ON")
            yield db
    finally:
        os.close(fd)
