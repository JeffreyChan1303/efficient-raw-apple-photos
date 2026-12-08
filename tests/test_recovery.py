import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from efficient_raw_photos.catalog import Catalog
from efficient_raw_photos.cli import main
from efficient_raw_photos.model import Manifest, Resource, SafetyError
from efficient_raw_photos.recovery import (
    RecoveryRecord, discover_recovery_records, rebuild_cloud_catalog, replicate, restore_original,
)
from efficient_raw_photos.restore_journal import RestoreAttempt, RestoreJournal
from efficient_raw_photos.s3 import S3Archive
from efficient_raw_photos.storage import ObjectStore
from efficient_raw_photos.upload_journal import UploadJournal


class MissingObject(Exception):
    response = {"Error": {"Code": "404"}}


class MemoryS3:
    """Stores versioned objects and models the missing STANDARD HEAD header."""

    def __init__(self):
        self.objects = {}
        self.restore_requests = []
        self.fail_recovery_put = False

    def get_bucket_versioning(self, **kwargs):
        return {"Status": "Enabled"}

    def put_object(self, *, Key, Body, StorageClass, ChecksumSHA256, IfNoneMatch, **kwargs):
        if self.fail_recovery_put and Key.startswith("recovery/"):
            raise TimeoutError("connection lost before publication")
        if IfNoneMatch != "*" or Key in self.objects:
            raise AssertionError("Unexpected replacement")
        data = Body.read()
        head = {"VersionId": str(len(self.objects) + 1),
                "ContentLength": len(data), "ChecksumSHA256": ChecksumSHA256,
                "ChecksumType": "FULL_OBJECT"}
        if StorageClass != "STANDARD":
            head["StorageClass"] = StorageClass
        self.objects[Key] = (head, data)
        return {"VersionId": head["VersionId"]}

    def head_object(self, *, Key, VersionId=None, **kwargs):
        if Key not in self.objects:
            raise MissingObject
        head, _ = self.objects[Key]
        if VersionId is not None and VersionId != head["VersionId"]:
            raise MissingObject
        return head.copy()

    def restore_object(self, *, Key, VersionId, **kwargs):
        self.head_object(Key=Key, VersionId=VersionId)
        self.restore_requests.append((Key, VersionId))
        self.objects[Key][0]["Restore"] = 'ongoing-request="true"'

    def get_object(self, *, Key, VersionId, **kwargs):
        head = self.head_object(Key=Key, VersionId=VersionId)
        return {"Body": io.BytesIO(self.objects[Key][1]), "VersionId": head["VersionId"]}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = b"archive fixture with no Photos data"
        self.resource = Resource(hashlib.sha256(self.data).hexdigest(), len(self.data),
                                 "original.bin", "original")
        self.manifest = Manifest("synthetic:restore", (self.resource,), {})
        self.client = MemoryS3()
        self.cloud = S3Archive(self.client, "test-archive", "123456789012", approved=True)

    def archive(self, store):
        store.put_resource(self.resource, io.BytesIO(self.data))
        return replicate(store, self.cloud, self.manifest)

    def test_cloud_only_recovery_after_hdd_and_catalog_loss(self):
        with tempfile.TemporaryDirectory() as hdd:
            with ObjectStore.synthetic(Path(hdd)) as store:
                record, index = self.archive(store)
                local = Path(hdd) / "recovery" / (record.identifier + ".json")
                self.assertEqual(local.read_bytes(), record.encode())
        restarted = S3Archive(self.client, "test-archive", "123456789012", approved=True)
        downloaded = restarted.read_recovery_record(record.identifier, index.version_id)
        recovered = RecoveryRecord.decode(downloaded, record.identifier)
        dest = self.root / "recovered.bin"
        journal_path = self.root / "restores.sqlite"
        self.assertEqual(restore_original(self.resource, dest, archive=restarted,
                                          record=recovered, journal=RestoreJournal(journal_path)),
                         "restore-requested")
        self.assertEqual(restore_original(self.resource, dest, archive=restarted,
                                          record=recovered, journal=RestoreJournal(journal_path)),
                         "restore-pending")
        self.assertFalse(dest.exists())
        receipt = recovered.receipt_for(self.resource, restarted)
        self.assertEqual(self.client.restore_requests, [(receipt.key, receipt.version_id)])
        self.client.objects[receipt.key][0]["Restore"] = (
            'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00 GMT"')
        self.assertEqual(restore_original(self.resource, dest, archive=restarted,
                                          record=recovered, journal=RestoreJournal(journal_path)),
                         "restored-from-s3")
        self.assertEqual(dest.read_bytes(), self.data)
        events = RestoreJournal(journal_path).events(self.resource, dest)
        self.assertEqual([event.status for event in events if event.version_id is not None],
                         ["requesting", "restore-requested", "restore-pending", "publishing",
                          "restored-from-s3"])
        self.assertEqual({(event.bucket_owner, event.bucket, event.version_id) for event in events
                          if event.version_id is not None},
                         {(restarted.owner, restarted.bucket, receipt.version_id)})
        self.assertTrue(events[-1].observed_at)

    def test_retry_verifies_output_after_interruption_between_publish_and_receipt(self):
        dest = self.root / "recovered.bin"
        journal_path = self.root / "restores.sqlite"
        append = RestoreAttempt.append

        def interrupt_completion(attempt, status, **fields):
            if status == "restored-from-hdd":
                raise KeyboardInterrupt
            return append(attempt, status, **fields)

        with ObjectStore.synthetic(self.root / "archive") as store:
            store.put_resource(self.resource, io.BytesIO(self.data))
            with patch.object(RestoreAttempt, "append", interrupt_completion):
                with self.assertRaises(KeyboardInterrupt):
                    restore_original(self.resource, dest, store=store,
                                     journal=RestoreJournal(journal_path))
        self.assertEqual(dest.read_bytes(), self.data)
        restarted = RestoreJournal(journal_path)
        self.assertEqual(restore_original(self.resource, dest, journal=restarted),
                         "verified-existing")
        self.assertEqual([event.status for event in restarted.events(self.resource, dest)],
                         ["started", "publishing", "started", "verified-existing"])
        dest.write_bytes(b"corrupt")
        with self.assertRaises(SafetyError):
            restore_original(self.resource, dest, journal=restarted)
        self.assertEqual(dest.read_bytes(), b"corrupt")
        self.assertEqual(restarted.events(self.resource, dest)[-1].error_type, "SafetyError")

    def test_lost_restore_request_response_is_reconciled_from_s3(self):
        with ObjectStore.synthetic(self.root / "archive") as store:
            record, _ = self.archive(store)
        dest = self.root / "recovered.bin"
        journal_path = self.root / "restores.sqlite"
        request = self.client.restore_object

        def lose_response(**kwargs):
            request(**kwargs)
            raise TimeoutError("lost response after S3 accepted the request")

        with patch.object(self.client, "restore_object", side_effect=lose_response):
            with self.assertRaises(TimeoutError):
                restore_original(self.resource, dest, archive=self.cloud, record=record,
                                 journal=RestoreJournal(journal_path))
        restarted = RestoreJournal(journal_path)
        self.assertEqual(restore_original(self.resource, dest, archive=self.cloud, record=record,
                                          journal=restarted), "restore-pending")
        self.assertEqual(len(self.client.restore_requests), 1)
        events = restarted.events(self.resource, dest)
        self.assertEqual([event.status for event in events],
                         ["started", "requesting", "failed", "started", "restore-pending"])
        self.assertEqual(events[2].error_type, "TimeoutError")
        self.assertFalse(dest.exists())

    def test_unrelated_existing_output_cannot_be_claimed_or_overwritten(self):
        dest = self.root / "preexisting.bin"
        dest.write_bytes(self.data)
        journal = RestoreJournal(self.root / "restores.sqlite")
        with self.assertRaises(FileExistsError):
            restore_original(self.resource, dest, journal=journal)
        self.assertEqual(dest.read_bytes(), self.data)
        self.assertEqual([event.status for event in journal.events(self.resource, dest)],
                         ["started", "failed"])

    def test_retry_after_recovery_replication_failure_keeps_object_version(self):
        with ObjectStore.synthetic(self.root / "archive") as store:
            self.client.fail_recovery_put = True
            with self.assertRaises(TimeoutError):
                self.archive(store)
            self.assertEqual(set(self.client.objects), {self.resource.key})
            self.assertEqual(len(list((self.root / "archive/recovery").iterdir())), 1)
            self.client.fail_recovery_put = False
            record, index = self.archive(store)
            self.assertEqual(self.archive(store), (record, index))
        self.assertEqual(len(self.client.objects), 2)
        self.assertEqual(record.uploads[0].version_id, "1")

    def test_replication_journal_resumes_from_verified_resource_after_restart(self):
        journal_path = self.root / "uploads.sqlite"
        second_data = b"second resource"
        second = Resource(hashlib.sha256(second_data).hexdigest(), len(second_data),
                          "second.bin", "sidecar")
        manifest = Manifest("synthetic:journal", (self.resource, second), {})
        with ObjectStore.synthetic(self.root / "archive") as store:
            store.put_resource(self.resource, io.BytesIO(self.data))
            store.put_resource(second, io.BytesIO(second_data))
            put = self.client.put_object

            def interrupt_second(**kwargs):
                if kwargs["Key"] == second.key:
                    raise TimeoutError("private request details")
                return put(**kwargs)

            with patch.object(self.client, "put_object", side_effect=interrupt_second):
                with self.assertRaises(TimeoutError):
                    replicate(store, self.cloud, manifest, journal=UploadJournal(journal_path))

        with closing(sqlite3.connect(journal_path)) as db:
            rows = db.execute(
                "SELECT step, status, attempts, last_error, receipt, finished_at "
                "FROM replication_steps"
            ).fetchall()
        steps = {step: values for step, *values in rows}
        self.assertEqual(steps[self.resource.key][:3], ["verified", 1, None])
        self.assertEqual(json.loads(steps[self.resource.key][3])["version_id"], "1")
        self.assertIsNotNone(steps[self.resource.key][4])
        self.assertEqual(steps[second.key][:4], ["failed", 1, "TimeoutError", None])

        restarted = S3Archive(self.client, self.cloud.bucket, self.cloud.owner, approved=True)
        with ObjectStore.synthetic(self.root / "archive") as store, \
                patch.object(self.client, "head_object", wraps=self.client.head_object) as head, \
                patch.object(self.client, "put_object", wraps=put) as upload:
            record, index = replicate(store, restarted, manifest, journal=UploadJournal(journal_path))
            self.assertEqual([call.kwargs["Key"] for call in upload.call_args_list],
                             [second.key, index.key])
            self.assertEqual([call.kwargs.get("VersionId") for call in head.call_args_list
                              if call.kwargs["Key"] == self.resource.key], ["1"])
            self.assertEqual(record.uploads[0].version_id, "1")

            # Even a byte-identical newer version cannot silently replace the recorded one.
            self.client.objects[self.resource.key][0]["VersionId"] = "replacement"
            with self.assertRaises(MissingObject):
                replicate(store, restarted, manifest, journal=UploadJournal(journal_path))
            self.assertEqual(upload.call_count, 2)

    def test_replication_rechecks_hdd_and_keeps_published_record_version(self):
        journal = UploadJournal(self.root / "uploads.sqlite")
        with ObjectStore.synthetic(self.root / "archive") as store:
            store.put_resource(self.resource, io.BytesIO(self.data))
            first = replicate(store, self.cloud, self.manifest, journal=journal)
            with patch.object(self.client, "get_object", wraps=self.client.get_object) as get:
                self.assertEqual(replicate(store, self.cloud, self.manifest, journal=journal), first)
                self.assertEqual(get.call_args.kwargs["VersionId"], first[1].version_id)
            path = self.root / "archive" / self.resource.key
            path.write_bytes(b"wrong")
            with self.assertRaises(SafetyError):
                replicate(store, self.cloud, self.manifest, journal=journal)

    def test_rebuild_catalog_from_paginated_history_after_hdd_loss(self):
        second = Manifest("synthetic:second", (self.resource,), {})
        with tempfile.TemporaryDirectory() as hdd:
            with ObjectStore.synthetic(Path(hdd)) as store:
                first, first_index = self.archive(store)
                other, other_index = replicate(store, self.cloud, second)

        # A delete marker hides the first record from a current-object listing.
        pages = [
            {"DeleteMarkers": [{"Key": first_index.key, "VersionId": "deleted"}]},
            {"Versions": [{"Key": "recovery/notes.txt", "VersionId": "unrelated"},
                          {"Key": first_index.key, "VersionId": first_index.version_id,
                           "IsLatest": False}]},
            {"Versions": [{"Key": other_index.key, "VersionId": other_index.version_id}]},
        ]
        with patch.object(self.client, "get_paginator", create=True) as paginate, \
                patch.object(self.client, "get_object", wraps=self.client.get_object) as download:
            paginate.return_value.paginate.side_effect = lambda **kwargs: iter(pages)
            with Catalog(self.root / "recovered.sqlite") as catalog:
                self.assertEqual(rebuild_cloud_catalog(self.cloud, catalog), 2)
                self.assertEqual(catalog.search("synthetic:"), sorted([
                    (first.manifest.identifier, first.manifest.asset_id),
                    (other.manifest.identifier, other.manifest.asset_id),
                ]))
                self.assertEqual(rebuild_cloud_catalog(self.cloud, catalog), 0)
            paginate.assert_called_with("list_object_versions")
            paginate.return_value.paginate.assert_called_with(
                Bucket=self.cloud.bucket, Prefix="recovery/", ExpectedBucketOwner=self.cloud.owner)
            self.assertEqual(
                [(call.kwargs["Key"], call.kwargs["VersionId"]) for call in download.call_args_list],
                [(first_index.key, first_index.version_id),
                 (other_index.key, other_index.version_id)] * 2,
            )
        self.assertEqual(self.client.restore_requests, [])

    def test_rebuild_rolls_back_if_a_later_record_is_invalid(self):
        with ObjectStore.synthetic(self.root / "archive") as store:
            record, index = self.archive(store)
        foreign = RecoveryRecord(
            Manifest("synthetic:foreign", (self.resource,), {}), "000000000000", record.uploads)
        foreign_index = self.cloud.upload_recovery_record(foreign.encode())
        with patch.object(self.client, "get_paginator", create=True) as paginate, \
                Catalog(self.root / "recovered.sqlite") as catalog:
            paginate.return_value.paginate.return_value = [
                {"Versions": [{"Key": index.key, "VersionId": index.version_id}]},
                {"Versions": [{"Key": foreign_index.key, "VersionId": foreign_index.version_id}]},
            ]
            with self.assertRaisesRegex(SafetyError, "another archive"):
                rebuild_cloud_catalog(self.cloud, catalog)
            self.assertEqual(catalog.search(""), [])

    def test_unapproved_discovery_does_not_contact_s3(self):
        unapproved = S3Archive(self.client, self.cloud.bucket, self.cloud.owner)
        with patch.object(self.client, "get_paginator", create=True) as paginator:
            with self.assertRaisesRegex(SafetyError, "explicit cost approval"):
                list(discover_recovery_records(unapproved))
            paginator.assert_not_called()

    def test_hdd_is_preferred_and_destination_conflict_does_not_request_restore(self):
        with ObjectStore.synthetic(self.root / "archive") as store:
            record, _ = self.archive(store)
            dest = self.root / "recovered.bin"
            self.assertEqual(restore_original(self.resource, dest, store=store,
                                              archive=self.cloud, record=record),
                             "restored-from-hdd")
            with self.assertRaises(FileExistsError):
                restore_original(self.resource, dest, store=store,
                                 archive=self.cloud, record=record)
        self.assertEqual(self.client.restore_requests, [])

    def test_corrupt_hdd_falls_back_and_corrupt_cloud_bytes_are_rejected(self):
        with ObjectStore.synthetic(self.root / "archive") as store:
            record, _ = self.archive(store)
            (self.root / "archive" / self.resource.key).write_bytes(b"wrong HDD bytes")
            dest = self.root / "recovered.bin"
            self.assertEqual(restore_original(self.resource, dest, store=store,
                                              archive=self.cloud, record=record),
                             "restore-requested")
            head, _ = self.client.objects[self.resource.key]
            head["Restore"] = 'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00 GMT"'
            self.client.objects[self.resource.key] = (head, b"wrong S3 bytes")
            with self.assertRaises(SafetyError):
                restore_original(self.resource, dest, store=store, archive=self.cloud,
                                 record=record)
            self.assertFalse(dest.exists())

    def test_missing_object_blocks_record(self):
        with ObjectStore.synthetic(self.root / "archive") as store:
            with self.assertRaises(FileNotFoundError):
                replicate(store, self.cloud, self.manifest)
        self.assertEqual(self.client.objects, {})

    def test_mismatched_record_hash_and_missing_receipt_are_rejected(self):
        with ObjectStore.synthetic(self.root / "archive") as store:
            record, _ = self.archive(store)
        with self.assertRaises(SafetyError):
            RecoveryRecord.decode(record.encode() + b" ", record.identifier)
        with self.assertRaises(SafetyError):
            RecoveryRecord(self.manifest, self.cloud.owner, ())

    def test_two_resource_roles_sharing_bytes_have_one_cloud_object(self):
        paired = Resource(self.resource.sha256, self.resource.size, "second.bin", "paired")
        manifest = Manifest("synthetic:pair", (self.resource, paired), {})
        with ObjectStore.synthetic(self.root / "archive") as store:
            store.put_resource(self.resource, io.BytesIO(self.data))
            record, _ = replicate(store, self.cloud, manifest)
        self.assertEqual(record.manifest.resources, (self.resource, paired))
        self.assertEqual(len(record.uploads), 1)
        self.assertEqual(len(self.client.objects), 2)

    def test_local_cli_restores_selected_manifest_resource(self):
        archive = self.root / "archive"
        with ObjectStore.synthetic(archive) as store:
            store.put_resource(self.resource, io.BytesIO(self.data))
            store.put_manifest(self.manifest)
        config = self.root / "config.json"
        config.write_text(json.dumps({"mount_path": "/Volumes/Test", "volume_uuid": "test"}))
        manifest = archive / "manifests" / (self.manifest.identifier + ".json")
        dest = self.root / "recovered.bin"
        args = ["restore-local", "--config", str(config), "--manifest", str(manifest),
                "--resource-index", "0", "--destination", str(dest)]
        with patch.object(ObjectStore, "on_volume",
                          side_effect=lambda volume: ObjectStore.synthetic(archive)) as opener:
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(main(args), 0)
                self.assertEqual(json.loads(output.getvalue())["event"], "local_restore_verified")
            self.assertEqual(opener.call_args.args[0].uuid, "test")
            journal_path = self.root / "cli-restores.sqlite"
            dest = self.root / "journaled.bin"
            journaled_args = args[:-1] + [str(dest), "--restore-journal", str(journal_path)]
            for status in ("restored-from-hdd", "verified-existing"):
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    self.assertEqual(main(journaled_args), 0)
                    self.assertEqual(json.loads(output.getvalue())["status"], status)
        self.assertEqual(dest.read_bytes(), self.data)

    def test_scrub_local_reports_missing_and_corrupt_objects_and_deduplicates(self):
        paired = Resource(self.resource.sha256, self.resource.size, "paired.bin", "paired")
        sidecar_data = b"sidecar"
        sidecar = Resource(hashlib.sha256(sidecar_data).hexdigest(), len(sidecar_data),
                           "sidecar.bin", "sidecar")
        manifest = Manifest("synthetic:scrub", (self.resource, paired, sidecar), {})
        archive = self.root / "archive"
        with ObjectStore.synthetic(archive) as store:
            store.put_resource(self.resource, io.BytesIO(self.data))
            store.put_resource(sidecar, io.BytesIO(sidecar_data))
            store.put_manifest(manifest)

        config = self.root / "config.json"
        config.write_text(json.dumps({"mount_path": "/Volumes/Test", "volume_uuid": "test"}))
        path = archive / "manifests" / (manifest.identifier + ".json")
        args = ["scrub-local", "--config", str(config), "--manifest", str(path)]
        with patch.object(ObjectStore, "on_volume",
                          side_effect=lambda volume: ObjectStore.synthetic(archive)):
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(main(args), 0)
                self.assertEqual(json.loads(output.getvalue()), {
                    "event": "local_scrub_verified", "objects_checked": 2, "objects_verified": 2,
                    "bytes_verified": len(self.data) + len(sidecar_data), "failures": [],
                })
            corrupt = archive / self.resource.key
            corrupt.write_bytes(b"x" * self.resource.size)
            missing = archive / sidecar.key
            missing.unlink()
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(main(args), 1)
                self.assertEqual(json.loads(output.getvalue()), {
                    "event": "local_scrub_failed", "objects_checked": 2, "objects_verified": 0,
                    "bytes_verified": 0, "failures": [
                        {"resource_index": 0, "error_type": "SafetyError"},
                        {"resource_index": 2, "error_type": "FileNotFoundError"},
                    ],
                })
            self.assertEqual(corrupt.read_bytes(), b"x" * self.resource.size)
            self.assertFalse(missing.exists())

    def test_archive_wide_scrub_checks_inventory_and_counts_shared_bytes_once(self):
        archive = self.root / "archive"
        other = Manifest("synthetic:second-scrub", (self.resource,), {})
        config = self.root / "config.json"
        config.write_text(json.dumps({"mount_path": "/Volumes/Test", "volume_uuid": "test"}))
        args = ["scrub-local", "--all", "--config", str(config)]
        with ObjectStore.synthetic(archive) as store:
            store.put_resource(self.resource, io.BytesIO(self.data))
            store.put_manifest(self.manifest)
            store.put_manifest(other)
        with patch.object(ObjectStore, "on_volume",
                          side_effect=lambda volume: ObjectStore.synthetic(archive)):
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(main(args), 0)
                result = json.loads(output.getvalue())
                self.assertEqual(result["manifests_checked"], 2)
                self.assertEqual(result["objects_checked"], 1)
                self.assertEqual(result["bytes_verified"], len(self.data))
            path = archive / "manifests" / (other.identifier + ".json")
            path.write_bytes(b"bad inventory")
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(main(args), 1)
                self.assertEqual(json.loads(output.getvalue()), {
                    "event": "operation_failed", "error_type": "SafetyError",
                })
            path.unlink()
            path.symlink_to(archive / "manifests" / (self.manifest.identifier + ".json"))
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(main(args), 1)
                self.assertEqual(json.loads(output.getvalue())["event"], "operation_failed")

    def test_archive_wide_scrub_does_not_report_empty_inventory_as_verified(self):
        archive = self.root / "archive"
        (archive / "manifests").mkdir(parents=True)
        config = self.root / "config.json"
        config.write_text(json.dumps({"mount_path": "/Volumes/Test", "volume_uuid": "test"}))
        args = ["scrub-local", "--all", "--config", str(config)]
        with patch.object(ObjectStore, "on_volume",
                          side_effect=lambda volume: ObjectStore.synthetic(archive)):
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(main(args), 1)
                self.assertEqual(json.loads(output.getvalue()), {
                    "event": "operation_failed", "error_type": "SafetyError",
                })

    def test_interrupted_cloud_download_never_publishes_destination(self):
        class BrokenBody(io.BytesIO):
            def read(self, size=-1):
                raise TimeoutError("download interrupted")

        with ObjectStore.synthetic(self.root / "archive") as store:
            record, _ = self.archive(store)
        receipt = record.uploads[0]
        self.client.objects[receipt.key][0]["Restore"] = (
            'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00 GMT"')
        body = BrokenBody()
        dest = self.root / "recovered.bin"
        with patch.object(self.client, "get_object", return_value={
                "Body": body, "VersionId": receipt.version_id}):
            with self.assertRaises(TimeoutError):
                restore_original(self.resource, dest, archive=self.cloud, record=record)
        self.assertTrue(body.closed)
        self.assertFalse(dest.exists())
        self.assertEqual(list(self.root.glob(".restore-*")), [])
