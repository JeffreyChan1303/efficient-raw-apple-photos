"""Portable recovery records and coordination for the archive path."""
from __future__ import annotations

import hashlib
import io
import json
import re
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Iterator, Optional, Tuple

from .catalog import Catalog
from .model import Manifest, Resource, SafetyError, canonical
from .replication_journal import ReplicationJob
from .restore_journal import RestoreAttempt, RestoreJournal
from .s3 import MAX_SINGLE_PUT, S3Archive, UploadReceipt
from .storage import ObjectStore, restore_stream, verify_recovered_file
from .upload_journal import UploadJournal


@dataclass(frozen=True)
class RecoveryRecord:
    manifest: Manifest
    bucket_owner: str
    uploads: Tuple[UploadReceipt, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.bucket_owner, str) or not re.fullmatch(r"[0-9]{12}", self.bucket_owner):
            raise SafetyError("Invalid recovery bucket owner")
        expected = {(resource.key, resource.sha256, resource.size)
                    for resource in self.manifest.resources}
        actual = {(upload.key, upload.sha256, upload.size) for upload in self.uploads}
        if actual != expected or len(self.uploads) != len(expected):
            raise SafetyError("Recovery record must cover every original object exactly once")
        if len({upload.bucket for upload in self.uploads}) != 1:
            raise SafetyError("Recovery uploads must share one archive bucket")
        for upload in self.uploads:
            if (not isinstance(upload.bucket, str) or not upload.bucket
                    or not isinstance(upload.version_id, str) or upload.version_id in ("", "null")
                    or type(upload.size) is not int
                    or upload.verification != "s3-upload-checksum-only"):
                raise SafetyError("Invalid cloud upload evidence")

    def encode(self) -> bytes:
        return canonical({"schema_version": 1, **asdict(self)})

    @property
    def identifier(self) -> str:
        return hashlib.sha256(self.encode()).hexdigest()

    @classmethod
    def decode(cls, data: bytes, identifier: str) -> RecoveryRecord:
        if hashlib.sha256(data).hexdigest() != identifier:
            raise SafetyError("Recovery record checksum mismatch")
        try:
            payload = json.loads(data)
            record = cls(Manifest.decode(canonical(payload["manifest"])),
                         payload["bucket_owner"],
                         tuple(UploadReceipt(**item) for item in payload["uploads"]))
            if record.encode() != data:
                raise SafetyError("Invalid or unsupported recovery record encoding")
            return record
        except (ValueError, TypeError, KeyError) as exc:
            raise SafetyError("Invalid recovery record") from exc

    def receipt_for(self, resource: Resource, archive: S3Archive) -> UploadReceipt:
        if archive.owner != self.bucket_owner or resource not in self.manifest.resources:
            raise SafetyError("Recovery request does not match the record")
        receipt = next(upload for upload in self.uploads if upload.key == resource.key)
        if receipt.bucket != archive.bucket:
            raise SafetyError("Recovery bucket does not match the record")
        return receipt


def replicate(store: ObjectStore, archive: S3Archive,
              manifest: Manifest, *, journal: Optional[UploadJournal] = None
              ) -> Tuple[RecoveryRecord, UploadReceipt]:
    """Persist the inventory and exact upload versions on both storage targets."""
    if not archive.approved:
        raise SafetyError("AWS operations require explicit cost approval")
    if journal is None and any(resource.size > MAX_SINGLE_PUT for resource in manifest.resources):
        raise SafetyError("A durable journal is required for multipart upload")
    # Freeze mutable metadata before writing any manifests.
    manifest = Manifest.decode(manifest.encode())
    if journal is None:
        return _replicate(store, archive, manifest, None, None)
    with journal.replication_session() as db:
        job = ReplicationJob(db, archive.owner, archive.bucket, manifest.identifier)
        return _replicate(store, archive, manifest, journal, job)


def _replicate(store: ObjectStore, archive: S3Archive, manifest: Manifest,
               journal: Optional[UploadJournal], job: Optional[ReplicationJob]
               ) -> Tuple[RecoveryRecord, UploadReceipt]:
    store.put_manifest(manifest)
    receipts = {}
    for resource in manifest.resources:
        if resource.key in receipts:
            continue
        upload = partial(_replicate_resource, store, archive, resource, journal)
        receipts[resource.key] = job.run(resource.key, upload) if job else upload(None)
    record = RecoveryRecord(manifest, archive.owner, tuple(receipts.values()))
    publish = partial(_publish_recovery_record, store, archive, record)
    record_receipt = job.run("recovery", publish) if job else publish(None)
    return record, record_receipt


def _replicate_resource(store: ObjectStore, archive: S3Archive, resource: Resource,
                        journal: Optional[UploadJournal],
                        previous: Optional[UploadReceipt]) -> UploadReceipt:
    if resource.size <= MAX_SINGLE_PUT:
        if previous is not None:
            store.verify(resource)
            return archive.verify_original_upload(resource, previous)
        return archive.upload(resource, store.read_resource(resource, MAX_SINGLE_PUT))
    if journal is None:
        raise SafetyError("A durable journal is required for multipart upload")
    with store.open_resource(resource) as source:
        if previous is not None:
            return archive.verify_original_upload(resource, previous, multipart_source=source)
        return archive.upload_multipart(resource, source, journal)


def _publish_recovery_record(store: ObjectStore, archive: S3Archive, record: RecoveryRecord,
                             previous: Optional[UploadReceipt]) -> UploadReceipt:
    data = record.encode()
    identifier = hashlib.sha256(data).hexdigest()
    filename = identifier + ".json"
    store.put("recovery", filename, io.BytesIO(data), identifier, len(data))
    if previous is None:
        return archive.upload_recovery_record(data)
    if (not isinstance(previous.version_id, str) or previous.version_id in ("", "null")
            or previous != UploadReceipt(archive.bucket, "recovery/" + filename,
                                        previous.version_id, identifier, len(data))):
        raise SafetyError("Journal receipt does not match the recovery record")
    archive.read_recovery_record(identifier, previous.version_id)
    return previous


def discover_recovery_records(archive: S3Archive) -> Iterator[RecoveryRecord]:
    """Read and validate each discoverable record from its exact S3 version."""
    for identifier, version in archive.recovery_record_versions():
        record = RecoveryRecord.decode(archive.read_recovery_record(identifier, version),
                                       identifier)
        if record.bucket_owner != archive.owner or record.uploads[0].bucket != archive.bucket:
            raise SafetyError(f"Recovery record belongs to another archive: {identifier}")
        yield record


def rebuild_cloud_catalog(archive: S3Archive, catalog: Catalog) -> int:
    """Index discovered manifests in one transaction without retrieving originals."""
    return catalog.index_many(record.manifest for record in discover_recovery_records(archive))


def restore_original(resource: Resource, destination: Path, *,
                     store: Optional[ObjectStore] = None,
                     archive: Optional[S3Archive] = None,
                     record: Optional[RecoveryRecord] = None,
                     journal: Optional[RestoreJournal] = None) -> str:
    """Prefer HDD bytes. Cloud fallback reports retrieval state and verifies bytes."""
    if journal is None:
        return _restore_original(resource, destination, store, archive, record, None)
    if journal.path.resolve() == destination.resolve():
        raise SafetyError("Restore journal and destination must be different files")
    with journal.attempt(resource, destination) as attempt:
        attempt.append("started")
        try:
            if destination.exists() or destination.is_symlink():
                if not attempt.had_publication_attempt():
                    raise FileExistsError(destination)
                verify_recovered_file(resource, destination)
                attempt.append("verified-existing")
                return "verified-existing"
            return _restore_original(resource, destination, store, archive, record, attempt)
        except Exception as exc:
            attempt.append("failed", error_type=type(exc).__name__)
            raise


def _restore_original(resource: Resource, destination: Path, store: Optional[ObjectStore],
                      archive: Optional[S3Archive], record: Optional[RecoveryRecord],
                      attempt: Optional[RestoreAttempt]) -> str:
    if store is not None:
        # Verify the input first so a destination failure never triggers cloud work.
        try:
            store.verify(resource)
        except (OSError, SafetyError):
            if archive is None or record is None:
                raise
        else:
            if attempt is None:
                store.restore(resource, destination)
            else:
                store.restore(resource, destination,
                              before_publish=partial(attempt.append, "publishing"))
                attempt.append("restored-from-hdd")
            return "restored-from-hdd"
    if archive is None or record is None:
        raise SafetyError("No recovery source available")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    receipt = record.receipt_for(resource, archive)
    pin = {"owner": archive.owner, "bucket": receipt.bucket, "version": receipt.version_id}
    status = archive.restore_status(receipt)
    if status == "not-restored":
        if attempt is not None:
            attempt.append("requesting", **pin)
        archive.request_restore(receipt)
        result = "restore-requested"
    elif status == "pending":
        result = "restore-pending"
    else:
        before_publish = partial(attempt.append, "publishing", **pin) if attempt else None
        with archive.open_restored(receipt) as source:
            restore_stream(resource, source, destination, before_publish=before_publish)
        result = "restored-from-s3"
    if attempt is not None:
        attempt.append(result, **pin)
    return result
