import base64
import errno
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from efficient_raw_photos.catalog import Catalog
from efficient_raw_photos.cli import main
from efficient_raw_photos.config import Config
from efficient_raw_photos.model import Manifest, Resource, SafetyError, removal_recommendations
from efficient_raw_photos.s3 import S3Archive
from efficient_raw_photos.storage import ObjectStore
from efficient_raw_photos.volume import ExternalVolume


DATA = b"synthetic original bytes\x00\xff" * 100
RESOURCE = Resource(hashlib.sha256(DATA).hexdigest(), len(DATA), "original.bin", "original")
MANIFEST = Manifest("synthetic:1", (RESOURCE,), {"caption": "test", "albums": ["example"]})


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = ObjectStore.synthetic(self.root / "archive")
        self.addCleanup(self.store.__exit__, None, None, None)

    def put(self):
        self.store.put_resource(RESOURCE, io.BytesIO(DATA))

    def test_round_trip_and_manifest_only_recovery(self):
        self.put()
        self.store.put_manifest(MANIFEST)
        self.store.restore(RESOURCE, self.root / "recovered")
        self.assertEqual((self.root / "recovered").read_bytes(), DATA)
        with Catalog(self.root / "new.sqlite") as catalog:
            self.assertEqual(catalog.rebuild(self.root / "archive/manifests"), 1)
            self.assertEqual(catalog.search("synthetic:1"), [(MANIFEST.identifier, "synthetic:1")])

    def test_retry_does_not_duplicate(self):
        for _ in range(3):
            self.put()
            self.store.put_manifest(MANIFEST)
        self.assertEqual(len(list((self.root / "archive/objects").iterdir())), 1)
        self.assertEqual(len(list((self.root / "archive/manifests").iterdir())), 1)

    def test_existing_object_retry_syncs_archive_and_object_directories(self):
        self.put()
        archive = self.root / "archive"
        target = archive / "objects" / RESOURCE.sha256
        inode = target.stat().st_ino
        sync = os.fsync
        for path in (archive, target.parent):
            with self.subTest(directory=path.name):
                def fail_at_directory(fd):
                    if os.path.samestat(os.fstat(fd), path.stat()):
                        raise OSError(errno.EIO, "simulated directory sync failure")
                    sync(fd)
                with patch("efficient_raw_photos.storage.os.fsync", side_effect=fail_at_directory):
                    with self.assertRaises(OSError):
                        self.put()
                self.put()
                self.assertEqual(target.stat().st_ino, inode)

    def test_corrupt_existing_object_is_never_overwritten(self):
        self.put()
        target = self.root / "archive/objects" / RESOURCE.sha256
        target.write_bytes(b"corrupt")
        with self.assertRaises(SafetyError):
            self.put()
        self.assertEqual(target.read_bytes(), b"corrupt")
        with self.assertRaises(SafetyError):
            self.store.put_manifest(MANIFEST)
        with self.assertRaises(SafetyError):
            self.store.restore(RESOURCE, self.root / "recovered")
        self.assertFalse((self.root / "recovered").exists())

    def test_incorrect_source_checksum(self):
        with self.assertRaises(SafetyError):
            self.store.put_resource(RESOURCE, io.BytesIO(b"wrong"))
        self.assertFalse((self.root / "archive/objects" / RESOURCE.sha256).exists())

    def test_source_grows(self):
        with self.assertRaises(SafetyError):
            self.store.put_resource(RESOURCE, io.BytesIO(DATA + b"extra"))

    def test_interrupted_copy_can_retry(self):
        class Broken(io.BytesIO):
            def read(self, size=-1):
                raise OSError("disconnected")
        with self.assertRaises(OSError):
            self.store.put_resource(RESOURCE, Broken(DATA))
        self.put()
        self.store.verify(RESOURCE)

    def test_disk_full(self):
        with patch("efficient_raw_photos.storage.durable", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                self.put()
        self.assertFalse((self.root / "archive/objects" / RESOURCE.sha256).exists())
        self.put()

    def test_read_back_failure_prevents_publish(self):
        original = self.store._verify_at
        def fail(directory, name, sha, size):
            if name.startswith(".partial-"):
                raise SafetyError("readback fault")
            return original(directory, name, sha, size)
        with patch.object(self.store, "_verify_at", side_effect=fail):
            with self.assertRaises(SafetyError):
                self.put()
        self.assertFalse((self.root / "archive/objects" / RESOURCE.sha256).exists())

    def test_restore_does_not_overwrite(self):
        self.put()
        target = self.root / "existing"
        target.write_bytes(b"keep me")
        with self.assertRaises(FileExistsError):
            self.store.restore(RESOURCE, target)
        self.assertEqual(target.read_bytes(), b"keep me")

    def test_symlink_archive_namespace(self):
        (self.root / "archive/objects").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            self.put()

    def test_symlink_object(self):
        (self.root / "archive/objects").mkdir()
        target = self.root / "outside"
        target.write_bytes(DATA)
        (self.root / "archive/objects" / RESOURCE.sha256).symlink_to(target)
        with self.assertRaises(OSError):
            self.put()

    def test_manifest_requires_all_resources(self):
        with self.assertRaises(FileNotFoundError):
            self.store.put_manifest(MANIFEST)
        self.assertFalse((self.root / "archive/manifests").exists())

    def test_actual_process_crash_mid_copy(self):
        # Child exits without finally blocks. Abandoned partials never count as originals.
        program = '''
import io, os, sys
from pathlib import Path
from efficient_raw_photos.storage import ObjectStore
from efficient_raw_photos.model import Resource
class Crash(io.BytesIO):
    def read(self, size=-1):
        os._exit(77)
r = Resource(sys.argv[2], int(sys.argv[3]), "original.bin", "original")
with ObjectStore.synthetic(Path(sys.argv[1])) as store:
    store.put_resource(r, Crash())
'''
        process = subprocess.run([sys.executable, "-c", program, str(self.root / "archive"),
                                  RESOURCE.sha256, str(RESOURCE.size)])
        self.assertEqual(process.returncode, 77)
        self.assertFalse((self.root / "archive/objects" / RESOURCE.sha256).exists())
        self.put()
        self.store.verify(RESOURCE)

    def test_catalog_rollback(self):
        with Catalog(self.root / "index.sqlite") as catalog:
            catalog.index(MANIFEST)
            with self.assertRaises(RuntimeError):
                with catalog.db:
                    catalog.db.execute("DELETE FROM manifests")
                    raise RuntimeError("interrupted")
            self.assertEqual(len(catalog.search("synthetic")), 1)

    def test_catalog_rejects_tampered_manifest(self):
        self.put()
        self.store.put_manifest(MANIFEST)
        path = self.root / "archive/manifests" / (MANIFEST.identifier + ".json")
        changed = json.loads(path.read_text())
        changed["asset_id"] = "changed"
        path.write_text(json.dumps(changed))
        with Catalog(self.root / "index.sqlite") as catalog:
            with self.assertRaises(SafetyError):
                catalog.rebuild(path.parent)


class DomainTests(unittest.TestCase):
    def test_manifest_round_trip(self):
        self.assertEqual(Manifest.decode(MANIFEST.encode()), MANIFEST)

    def test_reject_unknown_schema(self):
        value = json.loads(MANIFEST.encode())
        value["schema_version"] = 2
        with self.assertRaises(SafetyError):
            Manifest.decode(json.dumps(value).encode())

    def test_reject_traversal(self):
        for name in ("../file", "/file", "..", "x\\file"):
            with self.assertRaises(SafetyError):
                Resource(RESOURCE.sha256, 1, name, "original")

    def test_reject_duplicate_json_keys(self):
        with self.assertRaises(SafetyError):
            Manifest.decode(b'{"asset_id":"a","asset_id":"b"}')

    def test_reject_invalid_config(self):
        for kwargs in ({"dry_run": False}, {"dry_run": 1}, {"video_mbps": True},
                       {"photo_megapixels": 0}):
            with self.assertRaises(SafetyError):
                Config(**kwargs)

    def test_default_cli_does_not_touch_storage(self):
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(main([]), 0)
            self.assertTrue(json.loads(output.getvalue())["dry_run"])

    def test_invalid_manifest_types(self):
        for field, invalid in (("schema_version", True), ("asset_id", 4),
                               ("metadata", []), ("resources", None)):
            value = json.loads(MANIFEST.encode())
            value[field] = invalid
            with self.assertRaises(SafetyError):
                Manifest.decode(json.dumps(value).encode())

    def test_duplicate_config_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"dry_run":false,"dry_run":true}')
            with self.assertRaises(SafetyError):
                Config.load(path)

    def test_recommendations_always_disabled(self):
        self.assertEqual(removal_recommendations(), ())


class VolumeTests(unittest.TestCase):
    def test_disconnected_never_creates_folder(self):
        with tempfile.TemporaryDirectory() as root:
            mount = Path(root) / "missing"
            volume = ExternalVolume(mount, "expected", "archive", lambda _: {})
            with self.assertRaises(SafetyError):
                volume.open_archive()
            self.assertFalse(mount.exists())

    def test_wrong_uuid_and_internal_volume(self):
        for info in ({"VolumeUUID": "wrong", "Internal": False},
                     {"VolumeUUID": "expected", "Internal": True}):
            volume = ExternalVolume(Path("/Volumes/Archive"), "expected", "archive", lambda _: info)
            with self.assertRaises(SafetyError):
                volume.open_archive()

    def test_mount_path_without_real_mount_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            mount = Path(root)
            info = {"VolumeUUID": "expected", "Internal": False, "MountPoint": root}
            volume = ExternalVolume(mount, "expected", "archive", lambda _: info)
            with self.assertRaises(SafetyError):
                volume.open_archive()


class ServiceError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self):
        self.head = None
        self.puts = 0
        self.versioning = "Enabled"
        self.data = DATA
        self.last_put = None
        self.head_args = []
        self.error = None

    def get_bucket_versioning(self, **kwargs):
        if self.error:
            raise ServiceError(self.error)
        return {"Status": self.versioning}

    def head_object(self, **kwargs):
        self.head_args.append(kwargs)
        if self.head is None:
            raise ServiceError("404")
        return self.head.copy()

    def put_object(self, **kwargs):
        self.puts += 1
        self.last_put = kwargs
        self.data = kwargs["Body"].read()
        self.head = {"ChecksumSHA256": kwargs["ChecksumSHA256"],
                     "ChecksumType": "FULL_OBJECT", "ContentLength": len(self.data),
                     "VersionId": "version-1", "StorageClass": "DEEP_ARCHIVE"}
        return {"VersionId": "version-1"}

    def restore_object(self, **kwargs):
        self.restore_args = kwargs
        self.head["Restore"] = 'ongoing-request="true"'

    def get_object(self, **kwargs):
        self.get_args = kwargs
        return {"Body": io.BytesIO(self.data), "VersionId": self.head["VersionId"]}


class S3Tests(unittest.TestCase):
    def setUp(self):
        self.client = FakeS3()
        self.archive = S3Archive(self.client, "example", "123456789012", approved=True)

    def upload(self):
        return self.archive.upload(RESOURCE, DATA)

    def test_upload_checksum_version_and_retry(self):
        receipt = self.upload()
        self.assertEqual(receipt.verification, "s3-upload-checksum-only")
        self.assertEqual(self.client.last_put["IfNoneMatch"], "*")
        self.assertEqual(self.client.head_args[-1]["VersionId"], "version-1")
        self.assertEqual(self.upload(), receipt)
        self.assertEqual(self.client.puts, 1)

    def test_cost_guard(self):
        archive = S3Archive(self.client, "example", "123456789012")
        with self.assertRaises(SafetyError):
            archive.upload(RESOURCE, DATA)
        self.assertEqual(self.client.puts, 0)
        self.assertEqual(self.client.head_args, [])

    def test_versioning_required(self):
        self.client.versioning = "Suspended"
        with self.assertRaises(SafetyError):
            self.upload()
        self.assertEqual(self.client.puts, 0)

    def test_expired_credentials_propagate(self):
        self.client.error = "ExpiredToken"
        with self.assertRaises(ServiceError):
            self.upload()
        self.assertEqual(self.client.puts, 0)

    def test_access_denied_is_not_missing(self):
        with patch.object(self.client, "head_object", side_effect=ServiceError("AccessDenied")):
            with self.assertRaises(ServiceError):
                self.upload()
        self.assertEqual(self.client.puts, 0)

    def test_checksum_mismatch_and_etag_not_trusted(self):
        self.upload()
        self.client.head.pop("ChecksumSHA256")
        self.client.head["ETag"] = RESOURCE.sha256
        with self.assertRaises(SafetyError):
            self.upload()
        self.assertEqual(self.client.puts, 1)

    def test_composite_sha256_rejected(self):
        self.upload()
        self.client.head["ChecksumType"] = "COMPOSITE"
        with self.assertRaises(SafetyError):
            self.upload()

    def test_network_failure_after_commit_reconciles(self):
        original = self.client.put_object
        def lose_response(**kwargs):
            original(**kwargs)
            raise TimeoutError("response lost")
        with patch.object(self.client, "put_object", side_effect=lose_response):
            with self.assertRaises(TimeoutError):
                self.upload()
        self.upload()
        self.assertEqual(self.client.puts, 1)

    def test_restore_pending_then_verified(self):
        receipt = self.upload()
        self.archive.request_restore(receipt)
        self.assertEqual(self.archive.restore_status(receipt), "pending")
        with self.assertRaises(SafetyError):
            self.archive.read_restored(receipt)
        self.client.head["Restore"] = 'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00 GMT"'
        self.assertEqual(self.archive.read_restored(receipt), DATA)
        self.assertEqual(self.client.get_args["VersionId"], "version-1")

    def test_repeated_restore_request_is_not_reissued(self):
        receipt = self.upload()
        with patch.object(self.client, "restore_object", wraps=self.client.restore_object) as request:
            self.archive.request_restore(receipt)
            self.archive.request_restore(receipt)
            self.assertEqual(request.call_count, 1)
            self.client.head["Restore"] = 'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00 GMT"'
            self.archive.request_restore(receipt)
            self.assertEqual(request.call_count, 1)

    def test_restore_corruption(self):
        receipt = self.upload()
        self.client.head["Restore"] = 'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00 GMT"'
        self.client.data = b"corrupted"
        with self.assertRaises(SafetyError):
            self.archive.read_restored(receipt)

    def test_expired_restore_requires_a_new_request_for_the_same_version(self):
        receipt = self.upload()
        self.client.head["Restore"] = 'ongoing-request="false", expiry-date="Wed, 07 Nov 2012 00:00:00 GMT"'
        self.assertEqual(self.archive.restore_status(receipt), "not-restored")
        with patch.object(self.client, "get_object", wraps=self.client.get_object) as download:
            with self.assertRaises(SafetyError):
                self.archive.read_restored(receipt)
            download.assert_not_called()
        self.archive.request_restore(receipt)
        self.assertEqual(self.client.restore_args["VersionId"], receipt.version_id)
        self.assertEqual(self.archive.restore_status(receipt), "pending")

    def test_unrecognized_restore_header_cannot_trigger_a_paid_request(self):
        receipt = self.upload()
        for header in (
            'ongoing-request="false"',
            'ongoing-request="false", expiry-date="unknown"',
            'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00"',
            'unexpected="true", ongoing-request="true"',
        ):
            with self.subTest(header=header):
                self.client.head["Restore"] = header
                with patch.object(self.client, "restore_object") as request:
                    with self.assertRaises(SafetyError):
                        self.archive.request_restore(receipt)
                    request.assert_not_called()

    def test_large_upload_blocked_before_network(self):
        with patch("efficient_raw_photos.s3.MAX_SINGLE_PUT", 1):
            with self.assertRaises(SafetyError):
                self.upload()
        self.assertEqual(self.client.head_args, [])


if __name__ == "__main__":
    unittest.main()
