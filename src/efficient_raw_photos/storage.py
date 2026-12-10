"""Immutable files addressed by checksum, using pinned directory descriptors."""
from __future__ import annotations

import fcntl
import hashlib
import io
import os
import re
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, Optional

from .model import Manifest, Resource, SafetyError, digest
from .volume import ExternalVolume

MAX_MANIFEST_BYTES = 64 * 1024 * 1024


def durable(fd: int) -> None:
    os.fsync(fd)
    # macOS F_FULLFSYNC asks the drive to flush its cache as well. Some external
    # filesystems reject it: fail closed rather than claim durable completion.
    if hasattr(fcntl, "F_FULLFSYNC"):
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)


class ObjectStore:
    """Owns an already-open directory fd. Production callers use on_volume()."""
    def __init__(self, fd: int):
        self.fd = fd

    @classmethod
    def on_volume(cls, volume: ExternalVolume) -> ObjectStore:
        return cls(volume.open_archive())

    @classmethod
    def in_staging_directory(cls, root: Path) -> ObjectStore:
        """Open an explicit existing staging directory without creating it."""
        return cls(os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))

    @classmethod
    def synthetic(cls, root: Path) -> ObjectStore:
        """Test/demo only. Never represents a verified independent HDD backup."""
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return cls(os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))

    def __enter__(self) -> ObjectStore:
        return self

    def __exit__(self, *args: object) -> None:
        os.close(self.fd)

    def _directory(self, category: str, *, create: bool = False) -> int:
        if category not in ("objects", "manifests", "recovery"):
            raise SafetyError("Invalid archive namespace")
        if create:
            try:
                os.mkdir(category, mode=0o700, dir_fd=self.fd)
            except FileExistsError:
                pass
            # A retry may see a namespace created before a prior sync completed.
            os.fsync(self.fd)
        child = os.open(category, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
        if os.fstat(child).st_dev != os.fstat(self.fd).st_dev:
            os.close(child)
            raise SafetyError("Nested mount is not allowed")
        return child

    @staticmethod
    def _name(name: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}(?:\.json)?", name):
            raise SafetyError("Invalid content address")

    @staticmethod
    def _verify_at(directory: int, name: str, sha256: str, size: int) -> None:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise SafetyError("Archive object is not a regular file")
            if digest(stream) != (sha256, size):
                raise SafetyError("Archive read-back mismatch")

    def put(self, category: str, name: str, source: BinaryIO, sha256: str, size: int) -> None:
        """Copy, flush, reread, then publish without replacing any existing file."""
        self._name(name)
        directory = self._directory(category, create=True)
        temp = ".partial-" + uuid.uuid4().hex
        try:
            try:
                self._verify_at(directory, name, sha256, size)
                # The existing link may have been published by an interrupted attempt.
                os.fsync(directory)
                return
            except FileNotFoundError:
                pass
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as out:
                h, written = hashlib.sha256(), 0
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    written += len(block)
                    if written > size:
                        raise SafetyError("Source grew during copy")
                    h.update(block)
                    out.write(block)
                if (h.hexdigest(), written) != (sha256, size):
                    raise SafetyError("Source changed during copy")
                out.flush()
                durable(out.fileno())
            self._verify_at(directory, temp, sha256, size)
            try:
                os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory,
                        follow_symlinks=False)
            except FileExistsError:
                self._verify_at(directory, name, sha256, size)
            os.fsync(directory)
            self._verify_at(directory, name, sha256, size)
        finally:
            try:
                os.unlink(temp, dir_fd=directory)
                os.fsync(directory)
            except FileNotFoundError:
                pass
            finally:
                os.close(directory)

    def put_resource(self, resource: Resource, source: BinaryIO) -> None:
        self.put("objects", resource.sha256, source, resource.sha256, resource.size)

    def put_manifest(self, manifest: Manifest) -> None:
        # Never publish an inventory until ALL of its resources pass a fresh read.
        for resource in manifest.resources:
            self.verify(resource)
        data = manifest.encode()
        self.put("manifests", manifest.identifier + ".json", io.BytesIO(data),
                 manifest.identifier, len(data))

    def read_manifest(self, identifier: str) -> Manifest:
        """Read a single manifest by its full content address from this archive."""
        name = identifier + ".json"
        self._name(name)
        directory = self._directory("manifests")
        try:
            return self._read_manifest_at(directory, name)
        finally:
            os.close(directory)

    @staticmethod
    def _read_manifest_at(directory: int, name: str) -> Manifest:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise SafetyError("Archive manifest is not a regular file")
            data = source.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            raise SafetyError("Archive manifest exceeds the bounded read limit")
        if name != hashlib.sha256(data).hexdigest() + ".json":
            raise SafetyError("Manifest content address mismatch")
        return Manifest.decode(data)

    def iter_manifests(self) -> Iterator[Manifest]:
        """Read content-addressed manifests from the pinned archive directory."""
        try:
            directory = self._directory("manifests")
        except FileNotFoundError:
            return
        try:
            for name in sorted(os.listdir(directory)):
                if not name.endswith(".json"):
                    continue
                self._name(name)
                yield self._read_manifest_at(directory, name)
        finally:
            os.close(directory)

    def verify(self, resource: Resource) -> None:
        directory = self._directory("objects")
        try:
            self._verify_at(directory, resource.sha256, resource.sha256, resource.size)
        finally:
            os.close(directory)

    def read_resource(self, resource: Resource, limit: int) -> bytes:
        """Read bounded, verified bytes from the archive for the small-object uploader."""
        if resource.size > limit:
            raise SafetyError("Resource exceeds bounded read limit")
        with self.open_resource(resource) as stream:
            data = stream.read(resource.size + 1)
        if (hashlib.sha256(data).hexdigest(), len(data)) != (resource.sha256, resource.size):
            raise SafetyError("Archive read-back mismatch")
        return data

    @contextmanager
    def open_resource(self, resource: Resource) -> Iterator[BinaryIO]:
        directory = self._directory("objects")
        try:
            fd = os.open(resource.sha256, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
            with os.fdopen(fd, "rb") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise SafetyError("Archive object is not a regular file")
                yield source
        finally:
            os.close(directory)

    def restore(self, resource: Resource, destination: Path, *,
                before_publish: Optional[Callable[[], None]] = None) -> None:
        with self.open_resource(resource) as source:
            restore_stream(resource, source, destination, before_publish=before_publish)


def verify_recovered_file(resource: Resource, destination: Path) -> None:
    """Recheck an existing recovery file without following its symlink."""
    directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        ObjectStore._verify_at(directory, destination.name, resource.sha256, resource.size)
        os.fsync(directory)
    finally:
        os.close(directory)


def restore_stream(resource: Resource, source: BinaryIO, destination: Path, *,
                   before_publish: Optional[Callable[[], None]] = None) -> None:
    """Publish a verified recovery file into an existing directory without overwrite."""
    directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temp = ".restore-" + uuid.uuid4().hex
    created = False
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        created = True
        with os.fdopen(fd, "wb") as out:
            copied = 0
            while True:
                block = source.read(1024 * 1024)
                if not block:
                    break
                copied += len(block)
                if copied > resource.size:
                    raise SafetyError("Restore exceeds expected size")
                out.write(block)
            out.flush()
            durable(out.fileno())
        ObjectStore._verify_at(directory, temp, resource.sha256, resource.size)
        if before_publish is not None:
            before_publish()
        os.link(temp, destination.name, src_dir_fd=directory, dst_dir_fd=directory,
                follow_symlinks=False)
        os.fsync(directory)
    finally:
        try:
            if created:
                os.unlink(temp, dir_fd=directory)
        finally:
            os.close(directory)
