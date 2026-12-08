"""Exercise archive calls against the AWS SDK model without sending requests."""
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import boto3
    from botocore.exceptions import ClientError
    from botocore.response import StreamingBody
    from botocore.stub import ANY, Stubber
except ModuleNotFoundError:
    boto3 = None

from efficient_raw_photos.model import Resource
from efficient_raw_photos.s3 import S3Archive, checksum
from efficient_raw_photos.upload_journal import UploadJournal


@unittest.skipIf(boto3 is None, "optional boto3 SDK is unavailable")
class S3SdkTests(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="fixture",
            aws_secret_access_key="fixture", endpoint_url="http://127.0.0.1:1",
        )
        self.addCleanup(self.client.close)
        self.stub = Stubber(self.client)
        self.stub.activate()
        self.addCleanup(self.stub.deactivate)
        self.owner = "123456789012"
        self.bucket = "fixture-archive"
        self.archive = S3Archive(self.client, self.bucket, self.owner, approved=True)
        self.target = {"Bucket": self.bucket, "ExpectedBucketOwner": self.owner}
        self.version = "fixture-version"

    def upload_setup(self, resource):
        args = {**self.target, "Key": resource.key}
        self.stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, self.target)
        self.stub.add_client_error("head_object", "404", http_status_code=404,
                                   expected_params={**args, "ChecksumMode": "ENABLED"})
        return args

    def test_single_upload_and_restore_use_exact_object_version(self):
        data = b"small synthetic original"
        resource = Resource(hashlib.sha256(data).hexdigest(), len(data), "fixture.bin", "original")
        args = self.upload_setup(resource)
        digest = checksum(hashlib.sha256(data).digest())
        self.stub.add_response("put_object", {"VersionId": self.version}, {
            **args, "Body": ANY, "ContentLength": len(data), "StorageClass": "DEEP_ARCHIVE",
            "ServerSideEncryption": "AES256", "ChecksumAlgorithm": "SHA256",
            "ChecksumSHA256": digest, "IfNoneMatch": "*",
        })
        pinned = {**args, "VersionId": self.version}
        self.stub.add_response("head_object", {
            "VersionId": self.version, "ContentLength": len(data), "StorageClass": "DEEP_ARCHIVE",
            "ChecksumSHA256": digest, "ChecksumType": "FULL_OBJECT",
        }, {**pinned, "ChecksumMode": "ENABLED"})
        receipt = self.archive.upload(resource, data)
        self.assertEqual(receipt.version_id, self.version)

        self.stub.add_response("head_object", {"VersionId": self.version}, pinned)
        self.stub.add_response("restore_object", {}, {
            **pinned, "RestoreRequest": {"Days": 7, "GlacierJobParameters": {"Tier": "Bulk"}},
        })
        self.archive.request_restore(receipt)
        self.stub.add_response("head_object", {
            "VersionId": self.version, "Restore": 'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00 GMT"',
        }, pinned)
        self.stub.add_response("get_object", {
            "VersionId": self.version, "Body": StreamingBody(io.BytesIO(data), len(data)),
        }, {**pinned, "ChecksumMode": "ENABLED"})
        self.assertEqual(self.archive.read_restored(receipt), data)
        self.stub.assert_no_pending_responses()

    def test_multipart_create_resume_and_completion_match_the_sdk_model(self):
        data = b"abcdefgh"
        resource = Resource(hashlib.sha256(data).hexdigest(), len(data), "fixture.mov", "original")
        part_digests = [hashlib.sha256(part).digest() for part in (data[:4], data[4:])]
        first, second = map(checksum, part_digests)
        upload_id = "fixture-upload"
        args = self.upload_setup(resource)
        multipart = {**args, "UploadId": upload_id}
        self.stub.add_response("create_multipart_upload", {"UploadId": upload_id}, {
            **args, "StorageClass": "DEEP_ARCHIVE", "ServerSideEncryption": "AES256",
            "ChecksumAlgorithm": "SHA256", "ChecksumType": "COMPOSITE",
        })
        self.stub.add_response("upload_part", {"ETag": '"first"', "ChecksumSHA256": first}, {
            **multipart, "PartNumber": 1, "Body": ANY, "ContentLength": 4,
            "ChecksumAlgorithm": "SHA256", "ChecksumSHA256": first,
        })
        second_part = {
            **multipart, "PartNumber": 2, "Body": ANY, "ContentLength": 4,
            "ChecksumAlgorithm": "SHA256", "ChecksumSHA256": second,
        }
        self.stub.add_client_error("upload_part", "InternalError", http_status_code=500,
                                   expected_params=second_part)
        self.upload_setup(resource)
        self.stub.add_response("list_parts", {
            "Parts": [{"PartNumber": 1, "Size": 4, "ChecksumSHA256": first, "ETag": '"first"'}],
        }, {**multipart, "PartNumberMarker": 0})
        self.stub.add_response("upload_part", {"ETag": '"second"', "ChecksumSHA256": second},
                               second_part)
        self.stub.add_response("complete_multipart_upload", {"VersionId": self.version}, {
            **multipart, "MultipartUpload": {"Parts": [
                {"PartNumber": 1, "ETag": '"first"', "ChecksumSHA256": first},
                {"PartNumber": 2, "ETag": '"second"', "ChecksumSHA256": second},
            ]}, "ChecksumType": "COMPOSITE", "MpuObjectSize": len(data), "IfNoneMatch": "*",
        })
        self.stub.add_response("head_object", {
            "VersionId": self.version, "ContentLength": len(data), "StorageClass": "DEEP_ARCHIVE",
            "ChecksumSHA256": checksum(hashlib.sha256(b"".join(part_digests)).digest()) + "-2",
            "ChecksumType": "COMPOSITE",
        }, {**args, "VersionId": self.version, "ChecksumMode": "ENABLED"})

        with tempfile.TemporaryDirectory() as root, patch("efficient_raw_photos.s3.PART_SIZE", 4):
            journal_path = Path(root) / "upload.sqlite"
            with self.assertRaises(ClientError):
                self.archive.upload_multipart(resource, io.BytesIO(data), UploadJournal(journal_path))
            journal = UploadJournal(journal_path)
            receipt = self.archive.upload_multipart(resource, io.BytesIO(data), journal)
            with journal.session() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM uploads").fetchone()[0], 0)
        self.assertEqual(receipt.version_id, self.version)
        self.stub.assert_no_pending_responses()

    def test_recovery_discovery_passes_both_pagination_markers(self):
        identifier = "1" * 64
        key = f"recovery/{identifier}.json"
        args = {**self.target, "Prefix": "recovery/"}
        self.stub.add_response("list_object_versions", {
            "IsTruncated": True, "NextKeyMarker": key, "NextVersionIdMarker": "delete-marker",
            "DeleteMarkers": [{"Key": key, "VersionId": "delete-marker"}],
        }, args)
        self.stub.add_response("list_object_versions", {
            "IsTruncated": False, "Versions": [{"Key": key, "VersionId": self.version}],
        }, {**args, "KeyMarker": key, "VersionIdMarker": "delete-marker"})
        self.assertEqual(list(self.archive.recovery_record_versions()), [(identifier, self.version)])
        self.stub.assert_no_pending_responses()
