import base64
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from efficient_raw_photos.model import Manifest, Resource, SafetyError
from efficient_raw_photos.recovery import RecoveryRecord, replicate, restore_original
from efficient_raw_photos.s3 import S3Archive
from efficient_raw_photos.storage import ObjectStore
from efficient_raw_photos.upload_journal import UploadJournal
from test_recovery import MemoryS3


class S3Error(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class MultipartS3(MemoryS3):
    def __init__(self):
        super().__init__()
        self.active = {}
        self.count = 0
        self.sent = []
        self.lose_part = None
        self.lose_complete = False
        self.bad_checksum = False

    def create_multipart_upload(self, *, Key, ChecksumAlgorithm, ChecksumType, **kwargs):
        assert (ChecksumAlgorithm, ChecksumType) == ("SHA256", "COMPOSITE")
        assert kwargs["StorageClass"] == "DEEP_ARCHIVE"
        self.count += 1
        upload_id = str(self.count)
        self.active[upload_id] = {}
        return {"UploadId": upload_id}

    def list_parts(self, *, UploadId, PartNumberMarker, **kwargs):
        if UploadId not in self.active:
            raise S3Error("NoSuchUpload")
        assert type(PartNumberMarker) is int
        parts = [part for number, part in sorted(self.active[UploadId].items())
                 if number > PartNumberMarker]
        # Exercise pagination with one item per page.
        result = {"Parts": [parts[0][0]] if parts else [], "IsTruncated": len(parts) > 1}
        if len(parts) > 1:
            result["NextPartNumberMarker"] = parts[0][0]["PartNumber"]
        return result

    def upload_part(self, *, UploadId, PartNumber, Body, ContentLength, ChecksumSHA256, **kwargs):
        data = Body.read()
        assert len(data) == ContentLength
        assert base64.b64decode(ChecksumSHA256) == hashlib.sha256(data).digest()
        part = {"Size": len(data), "PartNumber": PartNumber, "ETag": f'"{PartNumber}"',
                "ChecksumSHA256": ChecksumSHA256}
        self.active[UploadId][PartNumber] = (part, data)
        self.sent.append(PartNumber)
        if PartNumber == self.lose_part:
            self.lose_part = None
            raise TimeoutError("S3 received part before response was lost")
        return part

    def complete_multipart_upload(self, *, Key, UploadId, MultipartUpload, IfNoneMatch,
                                  MpuObjectSize, ChecksumType, **kwargs):
        assert IfNoneMatch == "*"
        assert ChecksumType == "COMPOSITE"
        if Key in self.objects:
            raise S3Error("PreconditionFailed")
        bodies = []
        hashes = []
        for number, request in enumerate(MultipartUpload["Parts"], start=1):
            part, data = self.active[UploadId][number]
            assert request == {k: v for k, v in part.items() if k != "Size"}
            hashes.append(hashlib.sha256(data).digest())
            bodies.append(data)
        data = b"".join(bodies)
        encoded = base64.b64encode(hashlib.sha256(b"".join(hashes)).digest()).decode()
        head = {"ContentLength": len(data), "VersionId": f"version-{UploadId}",
                "ChecksumSHA256": f"{encoded}-{len(hashes)}" if not self.bad_checksum else "bad",
                "StorageClass": "DEEP_ARCHIVE", "ChecksumType": "COMPOSITE"}
        assert MpuObjectSize == len(data)
        self.objects[Key] = (head, data)
        del self.active[UploadId]
        if self.lose_complete:
            raise TimeoutError("S3 completed the object before response was lost")
        return {"VersionId": head["VersionId"]}


class MultipartTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.client = MultipartS3()
        self.source = b"first___second__last"
        self.resource = Resource(hashlib.sha256(self.source).hexdigest(), len(self.source),
                                 "video.mov", "original")
        self.journal_path = self.root / "uploads.sqlite"
        patches = [
            patch("efficient_raw_photos.s3.PART_SIZE", 8),
            patch("efficient_raw_photos.recovery.MAX_SINGLE_PUT", 16),
        ]
        for override in patches:
            override.start()
            self.addCleanup(override.stop)

    def archive(self, approved=True):
        return S3Archive(self.client, "archive", "123456789012", approved=approved)

    def upload(self, source=None):
        stream = io.BytesIO(self.source if source is None else source)
        return self.archive().upload_multipart(self.resource, stream, UploadJournal(self.journal_path))

    def test_restart_reuses_parts_including_lost_response_and_pagination(self):
        self.client.lose_part = 2
        with self.assertRaises(TimeoutError):
            self.upload()
        self.assertEqual(self.client.sent, [1, 2])
        receipt = self.upload()
        self.assertEqual(self.client.sent, [1, 2, 3])
        self.assertEqual(self.client.count, 1)
        self.assertEqual(self.upload(), receipt)

    def test_restart_after_lost_completion_does_not_create_a_version(self):
        self.client.lose_complete = True
        with self.assertRaises(TimeoutError):
            self.upload()
        receipt = self.upload()
        self.assertEqual(receipt.version_id, "version-1")
        self.assertEqual(self.client.count, 1)

    def test_bad_composite_checksum_never_yields_receipt(self):
        self.client.bad_checksum = True
        for _ in range(2):
            with self.assertRaisesRegex(SafetyError, "checksum"):
                self.upload()
        self.assertEqual(self.client.count, 1)

    def test_expired_upload_is_recreated(self):
        self.client.lose_part = 1
        with self.assertRaises(TimeoutError):
            self.upload()
        self.client.active.clear()
        self.assertEqual(self.upload().version_id, "version-2")

    def test_changed_source_and_unapproved_client_never_start_upload(self):
        with self.assertRaises(SafetyError):
            self.upload(self.source[:-1] + b"x")
        with self.assertRaises(SafetyError):
            self.archive(False).upload_multipart(self.resource, io.BytesIO(self.source),
                                                  UploadJournal(self.journal_path))
        self.assertEqual(self.client.count, 0)

    def test_second_process_cannot_use_locked_journal(self):
        with UploadJournal(self.journal_path).session():
            with self.assertRaisesRegex(SafetyError, "Another process"):
                self.upload()
        self.assertEqual(self.client.count, 0)

    def test_archive_replication_and_restore_round_trip(self):
        archive = self.archive()
        journal = UploadJournal(self.journal_path)
        manifest = Manifest("synthetic:video", (self.resource,), {})
        with ObjectStore.synthetic(self.root / "archive") as store:
            store.put_resource(self.resource, io.BytesIO(self.source))
            record, index = replicate(store, archive, manifest, journal=journal)
            self.assertEqual(replicate(store, archive, manifest,
                                       journal=UploadJournal(self.journal_path)), (record, index))
        record = RecoveryRecord.decode(archive.read_recovery_record(record.identifier,
                                                                    index.version_id),
                                       record.identifier)
        path = self.root / "restored.mov"
        self.assertEqual(restore_original(self.resource, path, archive=archive, record=record),
                         "restore-requested")
        self.client.objects[self.resource.key][0]["Restore"] = (
            'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00 GMT"')
        self.assertEqual(restore_original(self.resource, path, archive=archive, record=record),
                         "restored-from-s3")
        self.assertEqual(path.read_bytes(), self.source)

    def test_conditional_conflict_requires_a_new_multipart_id(self):
        with patch.object(self.client, "complete_multipart_upload",
                          side_effect=S3Error("ConditionalRequestConflict")):
            with self.assertRaises(S3Error):
                self.upload()
        self.assertEqual(self.upload().version_id, "version-2")


class MultipartProductionPartSizeTests(unittest.TestCase):
    def test_synthetic_object_over_single_put_limit(self):
        data = b"x" * (65 * 1024 * 1024)
        resource = Resource(hashlib.sha256(data).hexdigest(), len(data), "video.mov", "original")
        client = MultipartS3()
        archive = S3Archive(client, "archive", "123456789012", approved=True)
        with tempfile.TemporaryDirectory() as folder:
            receipt = archive.upload_multipart(resource, io.BytesIO(data),
                                               UploadJournal(Path(folder) / "uploads.sqlite"))
        self.assertEqual(client.sent, [1, 2])
        self.assertEqual(receipt.size, len(data))
        self.assertEqual(client.objects[resource.key][1], data)
