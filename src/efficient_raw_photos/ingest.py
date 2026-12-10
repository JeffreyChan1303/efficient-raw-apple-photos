"""Inventory and archive a user-selected folder of exported originals."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Dict, Iterator, List, Tuple

from .model import Manifest, Resource, SafetyError, canonical, digest
from .storage import ObjectStore

ORIGINAL_EXTENSIONS = frozenset({".dng", ".mov"})
SIDECAR_EXTENSION = ".xmp"
VIDEO_EXTENSIONS = frozenset({".mov", ".mp4", ".m4v"})
# A native descriptor has one resource and a handful of scalar fields. Media has its own file.
MAX_PHOTOS_DESCRIPTOR_BYTES = 16 * 1024
Fingerprint = Tuple[int, int, int, int, int]


@dataclass(frozen=True)
class IngestPlan:
    manifests: Tuple[Manifest, ...]
    skipped_names: Tuple[str, ...]


@contextmanager
def _open_folder(folder: Path) -> Iterator[int]:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def _fingerprint(info: os.stat_result) -> Fingerprint:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _source_fingerprint(directory: int, name: str) -> Fingerprint:
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise SafetyError("An export original or sidecar is not a regular file")
    return _fingerprint(info)


@contextmanager
def _open_source(directory: int, name: str, expected: Fingerprint) -> Iterator[BinaryIO]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or _fingerprint(info) != expected:
            raise SafetyError("An export file changed before it could be read")
        yield source
        if (_fingerprint(os.fstat(source.fileno())) != expected
                or _source_fingerprint(directory, name) != expected):
            raise SafetyError("An export file changed while it was being read")


def _groups(names: List[str]) -> Tuple[List[Tuple[str, ...]], Tuple[str, ...]]:
    by_stem: Dict[str, List[str]] = {}
    for name in sorted(names):
        stem = unicodedata.normalize("NFC", Path(name).stem).casefold()
        by_stem.setdefault(stem, []).append(name)

    accepted = []
    skipped = []
    for siblings in by_stem.values():
        originals = [name for name in siblings
                     if Path(name).suffix.lower() in ORIGINAL_EXTENSIONS]
        if not originals:
            skipped.extend(siblings)
            continue
        sidecars = [name for name in siblings if Path(name).suffix.lower() == SIDECAR_EXTENSION]
        if len(originals) > 1 or len(sidecars) > 1 or len(siblings) > len(originals) + len(sidecars):
            raise SafetyError("An export contains ambiguous same-stem resources")
        accepted.append((originals[0], *sidecars))
    return accepted, tuple(sorted(skipped))


def _manifest(directory: int, group: Tuple[str, ...], snapshots: Dict[str, Fingerprint]) -> Manifest:
    resources = []
    for index, name in enumerate(group):
        with _open_source(directory, name, snapshots[name]) as source:
            sha256, size = digest(source)
        if size == 0:
            raise SafetyError("An export original or sidecar is empty")
        resources.append(Resource(sha256, size, name, "xmp" if index else "original"))
    original = resources[0]
    identifier = hashlib.sha256(canonical([original.original_name, original.sha256])).hexdigest()
    return Manifest("folder-export:" + identifier, tuple(resources), {"source": "folder-export"})


def _inventory(directory: int) -> Tuple[IngestPlan, Fingerprint, Dict[str, Fingerprint]]:
    folder_state = _fingerprint(os.fstat(directory))
    groups, skipped_names = _groups(os.listdir(directory))
    snapshots = {name: _source_fingerprint(directory, name)
                 for group in groups for name in group}
    manifests = tuple(_manifest(directory, group, snapshots) for group in groups)
    _check_snapshot(directory, folder_state, snapshots)
    return IngestPlan(manifests, skipped_names), folder_state, snapshots


def _check_snapshot(directory: int, folder_state: Fingerprint,
                    snapshots: Dict[str, Fingerprint]) -> None:
    for name, expected in snapshots.items():
        if _source_fingerprint(directory, name) != expected:
            raise SafetyError("An export file changed during ingest")
    if _fingerprint(os.fstat(directory)) != folder_state:
        raise SafetyError("The export folder inventory changed during ingest")


def plan_ingest(folder: Path) -> IngestPlan:
    """Read a flat export folder, hash its selected files and report skipped entries."""
    with _open_folder(folder) as directory:
        plan, _, _ = _inventory(directory)
        return plan


def _store_resources(directory: int, store: ObjectStore, manifest: Manifest,
                     snapshots: Dict[str, Fingerprint]) -> None:
    for resource in manifest.resources:
        name = resource.original_name
        with _open_source(directory, name, snapshots[name]) as source:
            store.put_resource(resource, source)


def archive_video(source: Path, store: ObjectStore) -> Manifest:
    """Archive one explicitly selected video and its matching XMP sidecar, if present."""
    if source.suffix.lower() not in VIDEO_EXTENSIONS:
        raise SafetyError("Choose a MOV, MP4 or M4V video")
    with _open_folder(source.parent) as directory:
        if os.path.samestat(os.fstat(directory), os.fstat(store.fd)):
            raise SafetyError("The export folder and archive directory must differ")
        folder_state = _fingerprint(os.fstat(directory))
        stem = unicodedata.normalize("NFC", source.stem).casefold()
        sidecars = tuple(name for name in os.listdir(directory)
                         if Path(name).suffix.lower() == SIDECAR_EXTENSION
                         and unicodedata.normalize("NFC", Path(name).stem).casefold() == stem)
        if len(sidecars) > 1:
            raise SafetyError("The video has multiple matching XMP sidecars")
        group = (source.name, *sidecars)
        snapshots = {name: _source_fingerprint(directory, name) for name in group}
        manifest = _manifest(directory, group, snapshots)
        _store_resources(directory, store, manifest, snapshots)
        _check_snapshot(directory, folder_state, snapshots)
        store.put_manifest(manifest)
        return manifest


def _decode_photos_descriptor(descriptor: bytes) -> Manifest:
    try:
        # The Swift exporter writes UTF-8 JSON.
        descriptor.decode("utf-8")
        manifest = Manifest.decode(descriptor)
        # JSON escapes can decode to lone surrogates even when the input is UTF-8.
        manifest.encode()
    except (UnicodeError, RecursionError) as exc:
        raise SafetyError("Invalid Photos export descriptor") from exc

    metadata = manifest.metadata
    required = {"source", "kind", "uti"}
    uti = metadata.get("uti")
    if (metadata.keys() not in (required, required | {"photos_creation_date"})
            or metadata["source"] != "apple-photos"
            or metadata["kind"] not in ("photo", "video")
            or not isinstance(uti, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,254}", uti) is None
            or re.fullmatch(r"apple-photos:[0-9a-f]{64}", manifest.asset_id) is None
            or len(manifest.resources) != 1):
        raise SafetyError("Choose an export of a single original from the Photos exporter")

    if "photos_creation_date" in metadata:
        date = metadata["photos_creation_date"]
        if (not isinstance(date, str)
                or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", date) is None):
            raise SafetyError("The Photos creation date must be a UTC timestamp")
        try:
            datetime.strptime(date, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise SafetyError("The Photos creation date is invalid") from exc

    resource = manifest.resources[0]
    if resource.role != "original" or resource.size == 0:
        raise SafetyError("The Photos export is missing a full-quality original")
    return manifest


def archive_photos_export(folder: Path, store: ObjectStore) -> Manifest:
    """Verify and archive one original staged by the native Photos exporter."""
    with _open_folder(folder) as directory:
        if os.path.samestat(os.fstat(directory), os.fstat(store.fd)):
            raise SafetyError("The Photos export and archive directory must differ")
        folder_state = _fingerprint(os.fstat(directory))
        snapshots = {name: _source_fingerprint(directory, name) for name in ("manifest.json", "original")}
        with _open_source(directory, "manifest.json", snapshots["manifest.json"]) as source:
            descriptor = source.read(MAX_PHOTOS_DESCRIPTOR_BYTES + 1)
        if len(descriptor) > MAX_PHOTOS_DESCRIPTOR_BYTES:
            raise SafetyError("The Photos export descriptor is too large")
        manifest = _decode_photos_descriptor(descriptor)
        resource = manifest.resources[0]
        with _open_source(directory, "original", snapshots["original"]) as source:
            if (os.fstat(source.fileno()).st_size != resource.size
                    or digest(source) != (resource.sha256, resource.size)):
                raise SafetyError("The Photos export does not match its recorded checksum")
            source.seek(0)
            store.put_resource(resource, source)
        _check_snapshot(directory, folder_state, snapshots)
        store.put_manifest(manifest)
        return manifest


def archive_ingest(folder: Path, store: ObjectStore) -> IngestPlan:
    """Copy verified resources, then publish their portable manifests."""
    with _open_folder(folder) as directory:
        if os.path.samestat(os.fstat(directory), os.fstat(store.fd)):
            raise SafetyError("The export folder and archive directory must differ")
        plan, folder_state, snapshots = _inventory(directory)
        if not plan.manifests:
            raise SafetyError("The export folder contains no supported originals")
        for manifest in plan.manifests:
            _store_resources(directory, store, manifest, snapshots)

        # Publish the inventory after every copied resource and source snapshot passes.
        _check_snapshot(directory, folder_state, snapshots)
        for manifest in plan.manifests:
            store.put_manifest(manifest)
        return plan
