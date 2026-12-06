"""Rebuildable search index. Manifests, not SQLite, own recovery inventories."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable, List, Tuple

from .model import Manifest, SafetyError


class Catalog:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(str(path))
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA journal_mode=WAL")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self.db.close()
            raise SafetyError("Unsupported catalog schema")
        self.db.execute("CREATE TABLE IF NOT EXISTS manifests "
                        "(id TEXT PRIMARY KEY, asset_id TEXT NOT NULL, payload BLOB NOT NULL)")
        self.db.execute("PRAGMA user_version=1")
        self.db.commit()

    def __enter__(self) -> Catalog:
        return self

    def __exit__(self, *args: object) -> None:
        self.db.close()

    def index(self, manifest: Manifest) -> None:
        self.index_many((manifest,))

    def index_many(self, manifests: Iterable[Manifest]) -> int:
        """Index a batch atomically and return the number of new entries."""
        with self.db:
            return self.db.executemany(
                "INSERT OR IGNORE INTO manifests VALUES (?, ?, ?)",
                ((manifest.identifier, manifest.asset_id, manifest.encode())
                 for manifest in manifests),
            ).rowcount

    def search(self, query: str) -> List[Tuple[str, str]]:
        return self.db.execute("SELECT id, asset_id FROM manifests "
                               "WHERE instr(asset_id, ?) > 0 ORDER BY id", (query,)).fetchall()

    def rebuild(self, manifest_directory: Path) -> int:
        count = 0
        for path in sorted(manifest_directory.glob("*.json")):
            if path.is_symlink():
                raise SafetyError("Manifest symlinks are forbidden")
            manifest = Manifest.decode(path.read_bytes())
            if path.name != manifest.identifier + ".json":
                raise SafetyError("Manifest content address mismatch")
            self.index(manifest)
            count += 1
        return count
