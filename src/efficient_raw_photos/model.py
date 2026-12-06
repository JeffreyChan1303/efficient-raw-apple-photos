"""Portable archive identities. No external-service state belongs here."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, BinaryIO, Dict, Tuple


class SafetyError(RuntimeError):
    """An invariant could not be established; stop instead of guessing."""


def digest(stream: BinaryIO) -> Tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    while True:
        block = stream.read(1024 * 1024)
        if not block:
            break
        h.update(block)
        size += len(block)
    return h.hexdigest(), size


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class Resource:
    sha256: str
    size: int
    original_name: str
    role: str

    def __post_init__(self) -> None:
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise SafetyError("Invalid SHA-256")
        if type(self.size) is not int or self.size < 0:
            raise SafetyError("Invalid byte length")
        if (not isinstance(self.original_name, str) or not self.original_name or self.original_name in (".", "..")
                or any(c in self.original_name for c in ("/", "\\", "\x00"))):
            raise SafetyError("Resource name must be a filename")
        if not isinstance(self.role, str) or not self.role:
            raise SafetyError("Resource role is required")

    @property
    def key(self) -> str:
        return "objects/" + self.sha256


@dataclass(frozen=True)
class Manifest:
    """Immutable inventory, NOT a claim of backup safety or Photos completeness."""
    asset_id: str
    resources: Tuple[Resource, ...]
    metadata: Dict[str, Any]
    schema_version: int = 1

    def __post_init__(self) -> None:
        if (type(self.schema_version) is not int or self.schema_version != 1
                or not isinstance(self.asset_id, str) or not self.asset_id
                or not isinstance(self.resources, tuple) or not self.resources
                or not all(isinstance(r, Resource) for r in self.resources)
                or not isinstance(self.metadata, dict)):
            raise SafetyError("Unsupported or incomplete manifest")
        if len({(r.role, r.original_name) for r in self.resources}) != len(self.resources):
            raise SafetyError("Ambiguous resource identities")
        canonical(self.metadata)

    def encode(self) -> bytes:
        return canonical(asdict(self))

    @property
    def identifier(self) -> str:
        return hashlib.sha256(self.encode()).hexdigest()

    @classmethod
    def decode(cls, data: bytes) -> Manifest:
        def unique(pairs: Any) -> Dict[str, Any]:
            result = {}
            for k, v in pairs:
                if k in result:
                    raise SafetyError("Duplicate JSON key")
                result[k] = v
            return result
        try:
            value = json.loads(data, object_pairs_hook=unique)
            if set(value) != {"asset_id", "resources", "metadata", "schema_version"}:
                raise SafetyError("Unknown manifest fields")
            if not isinstance(value["metadata"], dict) or not isinstance(value["asset_id"], str):
                raise SafetyError("Invalid manifest types")
            value["resources"] = tuple(Resource(**r) for r in value["resources"])
            return cls(**value)
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            raise SafetyError("Invalid manifest") from exc


def removal_recommendations() -> Tuple[str, ...]:
    """Intentionally unavailable until real restore AND sync evidence exists."""
    return ()
