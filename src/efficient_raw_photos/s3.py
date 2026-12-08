"""S3 archival and recovery via an injected boto3-compatible client."""
from __future__ import annotations

import base64
import hashlib
import io
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, BinaryIO, Dict, Iterator, Optional, Tuple

from .model import Resource, SafetyError, canonical
from .upload_journal import UploadJournal

MAX_SINGLE_PUT = 64 * 1024 * 1024
PART_SIZE = 64 * 1024 * 1024
MAX_PARTS = 10_000


def checksum(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def error_code(exc: Exception) -> Optional[str]:
    return getattr(exc, "response", {}).get("Error", {}).get("Code")



@dataclass(frozen=True)
class UploadReceipt:
    bucket: str
    key: str
    version_id: str
    sha256: str
    size: int
    verification: str = "s3-upload-checksum-only"


class S3Archive:
    def __init__(self, client: Any, bucket: str, owner: str, approved: bool = False):
        if not bucket or len(owner) != 12 or not owner.isdigit():
            raise SafetyError("Bucket and AWS account ID are required")
        self.client, self.bucket, self.owner, self.approved = client, bucket, owner, approved

    def _allowed(self) -> None:
        if not self.approved:
            raise SafetyError("AWS operations require explicit cost approval")

    def _args(self, key: str) -> Dict[str, Any]:
        return {"Bucket": self.bucket, "Key": key, "ExpectedBucketOwner": self.owner}

    def _head(self, key: str, version: str = "") -> Dict[str, Any]:
        args = self._args(key)
        if version:
            args["VersionId"] = version
        return self.client.head_object(**args, ChecksumMode="ENABLED")

    def _receipt(self, resource: Resource, key: str, storage_class: str,
                 head: Dict[str, Any], composite: Optional[str] = None) -> UploadReceipt:
        expected = composite or checksum(bytes.fromhex(resource.sha256))
        checksum_type = "COMPOSITE" if composite else "FULL_OBJECT"
        version = head.get("VersionId")
        if (head.get("ChecksumSHA256") != expected
                or head.get("ContentLength") != resource.size
                or head.get("ChecksumType") != checksum_type
                or head.get("StorageClass", "STANDARD") != storage_class
                or not version or version == "null"):
            raise SafetyError("S3 version, storage class, size, or checksum is unverified")
        return UploadReceipt(self.bucket, key, version, resource.sha256, resource.size)

    def upload(self, resource: Resource, data: bytes) -> UploadReceipt:
        return self._upload(resource, data, resource.key, "DEEP_ARCHIVE")

    def upload_recovery_record(self, data: bytes) -> UploadReceipt:
        resource = Resource(hashlib.sha256(data).hexdigest(), len(data), "recovery.json", "recovery")
        key = "recovery/" + resource.sha256 + ".json"
        return self._upload(resource, data, key, "STANDARD")

    def _upload(self, resource: Resource, data: bytes, key: str,
                storage_class: str) -> UploadReceipt:
        self._allowed()
        if len(data) > MAX_SINGLE_PUT:
            raise SafetyError("Object exceeds the single-PUT limit")
        if (hashlib.sha256(data).hexdigest(), len(data)) != (resource.sha256, resource.size):
            raise SafetyError("Upload source mismatch")
        self._require_versioning()
        head = self._existing(key)
        if head is not None:
            return self._receipt(resource, key, storage_class, head)
        result = self.client.put_object(
            **self._args(key), Body=io.BytesIO(data), ContentLength=len(data),
            StorageClass=storage_class, ServerSideEncryption="AES256",
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=checksum(bytes.fromhex(resource.sha256)),
            IfNoneMatch="*")
        version = result.get("VersionId")
        if not version or version == "null":
            raise SafetyError("Upload did not return an immutable version ID")
        head = self._head(key, version)
        if head.get("VersionId") != version:
            raise SafetyError("HEAD returned an unexpected object version")
        return self._receipt(resource, key, storage_class, head)

    def _require_versioning(self) -> None:
        status = self.client.get_bucket_versioning(Bucket=self.bucket,
                                                   ExpectedBucketOwner=self.owner)
        if status.get("Status") != "Enabled":
            raise SafetyError("Bucket versioning must be enabled")

    def _existing(self, key: str) -> Optional[Dict[str, Any]]:
        try:
            return self._head(key)
        except Exception as exc:
            if error_code(exc) not in ("404", "NoSuchKey", "NotFound"):
                raise
            return None

    @staticmethod
    def _multipart_checksums(resource: Resource, source: BinaryIO) -> Tuple[bytes, ...]:
        if not 0 < resource.size <= PART_SIZE * MAX_PARTS:
            raise SafetyError("Object exceeds supported multipart size")
        whole = hashlib.sha256()
        parts = []
        source.seek(0)
        for offset in range(0, resource.size, PART_SIZE):
            length = min(PART_SIZE, resource.size - offset)
            data = source.read(length)
            if len(data) != length:
                raise SafetyError("Upload source has unexpected length")
            whole.update(data)
            parts.append(hashlib.sha256(data).digest())
        if source.read(1) or whole.hexdigest() != resource.sha256:
            raise SafetyError("Upload source mismatch")
        source.seek(0)
        return tuple(parts)

    @staticmethod
    def _composite_checksum(parts: Tuple[bytes, ...]) -> str:
        return checksum(hashlib.sha256(b"".join(parts)).digest()) + f"-{len(parts)}"

    def verify_original_upload(self, resource: Resource, receipt: UploadReceipt, *,
                               multipart_source: Optional[BinaryIO] = None) -> UploadReceipt:
        """Recheck the recorded version and its checksum against the original."""
        self._allowed()
        self._validate_receipt(receipt)
        if ((receipt.key, receipt.sha256, receipt.size) !=
                (resource.key, resource.sha256, resource.size)):
            raise SafetyError("Journal receipt does not match the original")
        composite = None
        if multipart_source is not None:
            composite = self._composite_checksum(
                self._multipart_checksums(resource, multipart_source))
        head = self._head(receipt.key, receipt.version_id)
        if self._receipt(resource, receipt.key, "DEEP_ARCHIVE", head, composite) != receipt:
            raise SafetyError("S3 returned a different upload receipt")
        return receipt

    def upload_multipart(self, resource: Resource, source: BinaryIO,
                         journal: UploadJournal) -> UploadReceipt:
        """Resume a seekable original using its journaled S3 upload ID."""
        self._allowed()
        parts = self._multipart_checksums(resource, source)
        composite = self._composite_checksum(parts)
        key = resource.key
        target = canonical([self.owner, self.bucket, key, resource.size, PART_SIZE]).decode()
        args = self._args(key)
        with journal.session() as db:
            self._require_versioning()
            head = self._existing(key)
            if head is not None:
                receipt = self._receipt(resource, key, "DEEP_ARCHIVE", head, composite)
                journal.clear(db, target)
                return receipt
            upload_id = journal.get(db, target)
            existing = {}
            if upload_id:
                try:
                    existing = self._list_parts(key, upload_id, len(parts))
                except Exception as exc:
                    if error_code(exc) != "NoSuchUpload":
                        raise
                    journal.clear(db, target)
                    # Completion may have won between HEAD and ListParts.
                    head = self._existing(key)
                    if head is not None:
                        return self._receipt(resource, key, "DEEP_ARCHIVE", head, composite)
                    upload_id = None
            if not upload_id:
                result = self.client.create_multipart_upload(
                    **args, StorageClass="DEEP_ARCHIVE", ServerSideEncryption="AES256",
                    ChecksumAlgorithm="SHA256", ChecksumType="COMPOSITE")
                upload_id = result.get("UploadId")
                if not isinstance(upload_id, str) or not upload_id:
                    raise SafetyError("S3 did not return an upload ID")
                journal.save(db, target, upload_id)

            completed = []
            for number, digest_bytes in enumerate(parts, start=1):
                length = min(PART_SIZE, resource.size - (number - 1) * PART_SIZE)
                expected = checksum(digest_bytes)
                remote = existing.get(number, {})
                if (remote.get("Size") != length or remote.get("ChecksumSHA256") != expected
                        or not remote.get("ETag")):
                    source.seek((number - 1) * PART_SIZE)
                    data = source.read(length)
                    if len(data) != length or hashlib.sha256(data).digest() != digest_bytes:
                        raise SafetyError("Upload source changed after verification")
                    remote = self.client.upload_part(
                        **args, UploadId=upload_id, PartNumber=number, Body=io.BytesIO(data),
                        ContentLength=length, ChecksumAlgorithm="SHA256", ChecksumSHA256=expected)
                    if remote.get("ChecksumSHA256") != expected or not remote.get("ETag"):
                        raise SafetyError("S3 part checksum is unverified")
                completed.append({"PartNumber": number, "ETag": remote["ETag"],
                                  "ChecksumSHA256": expected})
            try:
                result = self.client.complete_multipart_upload(
                    **args, UploadId=upload_id, MultipartUpload={"Parts": completed},
                    ChecksumType="COMPOSITE", MpuObjectSize=resource.size, IfNoneMatch="*")
            except Exception as exc:
                if error_code(exc) in ("409", "ConditionalRequestConflict"):
                    # S3 requires a fresh multipart ID after this conflict.
                    journal.clear(db, target)
                raise
            version = result.get("VersionId")
            if not isinstance(version, str) or version in ("", "null"):
                raise SafetyError("Completion did not return an immutable version ID")
            head = self._head(key, version)
            if head.get("VersionId") != version:
                raise SafetyError("HEAD returned an unexpected object version")
            receipt = self._receipt(resource, key, "DEEP_ARCHIVE", head, composite)
            journal.clear(db, target)
            return receipt

    def _list_parts(self, key: str, upload_id: str, part_count: int) -> Dict[int, Dict[str, Any]]:
        parts: Dict[int, Dict[str, Any]] = {}
        marker = 0
        while True:
            page = self.client.list_parts(**self._args(key), UploadId=upload_id,
                                          PartNumberMarker=marker)
            for part in page.get("Parts", []):
                number = part.get("PartNumber")
                if type(number) is not int or not marker < number <= part_count or number in parts:
                    raise SafetyError("S3 returned an invalid multipart inventory")
                parts[number] = part
            if not page.get("IsTruncated"):
                return parts
            try:
                next_marker = int(page.get("NextPartNumberMarker"))
            except (TypeError, ValueError) as exc:
                raise SafetyError("Invalid S3 part pagination") from exc
            if not marker < next_marker < part_count:
                raise SafetyError("Invalid S3 part pagination")
            marker = next_marker

    def recovery_record_versions(self) -> Iterator[Tuple[str, str]]:
        """Yield content addresses and exact versions, including older versions."""
        self._allowed()
        paginator = self.client.get_paginator("list_object_versions")
        for page in paginator.paginate(Bucket=self.bucket, Prefix="recovery/",
                                       ExpectedBucketOwner=self.owner):
            for entry in page.get("Versions", ()):
                key = entry.get("Key")
                if not isinstance(key, str):
                    raise SafetyError("Recovery listing contains an invalid object key")
                match = re.fullmatch(r"recovery/([0-9a-f]{64})\.json", key)
                if match is None:
                    continue
                version = entry.get("VersionId")
                if not isinstance(version, str) or version in ("", "null"):
                    raise SafetyError(f"Recovery record has no immutable version: {key}")
                yield match.group(1), version

    def read_recovery_record(self, sha256: str, version_id: str = "") -> bytes:
        self._allowed()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise SafetyError("Invalid recovery record ID")
        key = "recovery/" + sha256 + ".json"
        head = self._head(key, version_id)
        if version_id and head.get("VersionId") != version_id:
            raise SafetyError("HEAD returned an unexpected object version")
        size = head.get("ContentLength")
        resource = Resource(sha256, size, "recovery.json", "recovery")
        receipt = self._receipt(resource, key, "STANDARD", head)
        return self._download(receipt)

    def request_restore(self, receipt: UploadReceipt) -> None:
        self._allowed()
        self._validate_receipt(receipt)
        if self.restore_status(receipt) in ("pending", "available"):
            return
        try:
            self.client.restore_object(
                **self._args(receipt.key), VersionId=receipt.version_id,
                RestoreRequest={"Days": 7, "GlacierJobParameters": {"Tier": "Bulk"}})
        except Exception as exc:
            # A concurrent caller may have started retrieval between HEAD and POST.
            error = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if error != "RestoreAlreadyInProgress":
                raise

    def _validate_receipt(self, receipt: UploadReceipt) -> None:
        if (receipt.bucket != self.bucket or not isinstance(receipt.version_id, str)
                or receipt.version_id in ("", "null") or not isinstance(receipt.sha256, str)
                or receipt.key != "objects/" + receipt.sha256):
            raise SafetyError("Receipt does not identify this archive")

    def restore_status(self, receipt: UploadReceipt) -> str:
        self._allowed()
        self._validate_receipt(receipt)
        head = self.client.head_object(**self._args(receipt.key), VersionId=receipt.version_id)
        if head.get("VersionId") != receipt.version_id:
            raise SafetyError("HEAD returned an unexpected object version")
        status = head.get("Restore")
        if status is None:
            return "not-restored"
        if not isinstance(status, str):
            raise SafetyError("S3 returned an unrecognized restore status")
        if status == 'ongoing-request="true"':
            return "pending"
        match = re.fullmatch(r'ongoing-request="false",\s*expiry-date="([^"]+)"', status)
        if match is None:
            raise SafetyError("S3 returned an unrecognized restore status")
        try:
            expires_at = parsedate_to_datetime(match.group(1))
        except (TypeError, ValueError, OverflowError) as exc:
            raise SafetyError("S3 returned an invalid restore expiry date") from exc
        if expires_at.tzinfo is None:
            raise SafetyError("S3 restore expiry date has no timezone")
        return "available" if expires_at > datetime.now(timezone.utc) else "not-restored"

    @contextmanager
    def open_restored(self, receipt: UploadReceipt) -> Iterator[BinaryIO]:
        """Open the pinned version. Caller must verify the complete stream."""
        self._allowed()
        self._validate_receipt(receipt)
        if self.restore_status(receipt) != "available":
            raise SafetyError("Restore is not available")
        with self._open_download(receipt) as body:
            yield body

    def read_restored(self, receipt: UploadReceipt) -> bytes:
        self._allowed()
        self._validate_receipt(receipt)
        if self.restore_status(receipt) != "available":
            raise SafetyError("Restore is not available")
        return self._download(receipt)

    @contextmanager
    def _open_download(self, receipt: UploadReceipt) -> Iterator[BinaryIO]:
        response = self.client.get_object(**self._args(receipt.key), VersionId=receipt.version_id,
                                          ChecksumMode="ENABLED")
        body = response["Body"]
        try:
            if response.get("VersionId") != receipt.version_id:
                raise SafetyError("GET returned an unexpected object version")
            yield body
        finally:
            body.close()

    def _download(self, receipt: UploadReceipt) -> bytes:
        if not 0 <= receipt.size <= MAX_SINGLE_PUT:
            raise SafetyError("Object exceeds bounded download limit")
        with self._open_download(receipt) as body:
            chunks, size = [], 0
            while True:
                chunk = body.read(min(1024 * 1024, receipt.size + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > receipt.size:
                    raise SafetyError("Restored object exceeds recorded size")
        data = b"".join(chunks)
        if (hashlib.sha256(data).hexdigest(), len(data)) != (receipt.sha256, receipt.size):
            raise SafetyError("S3 restoration checksum mismatch")
        return data
