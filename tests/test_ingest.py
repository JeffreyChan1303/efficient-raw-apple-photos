import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from efficient_raw_photos.ingest import (
    MAX_PHOTOS_DESCRIPTOR_BYTES, archive_ingest, archive_photos_export, plan_ingest,
)
from efficient_raw_photos.model import Manifest, Resource, SafetyError
from efficient_raw_photos.storage import ObjectStore


class IngestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.export = root / "export"
        self.export.mkdir()
        self.archive = root / "archive"
        self.output = root / "restored.mov"

    def test_preview_groups_xmp_and_skips_unrelated_entries(self):
        (self.export / "IMG_0420.MOV").write_bytes(b"video fixture")
        (self.export / "img_0420.xmp").write_bytes(b"metadata fixture")
        (self.export / "IMG_0661.DNG").write_bytes(b"photo fixture")
        (self.export / "unpaired.xmp").write_bytes(b"orphan fixture")
        (self.export / "README.txt").write_bytes(b"ignored")
        (self.export / "subfolder").mkdir()

        plan = plan_ingest(self.export)
        self.assertEqual(plan, plan_ingest(self.export))
        self.assertEqual(plan.skipped_names, ("README.txt", "subfolder", "unpaired.xmp"))
        video, photo = plan.manifests
        self.assertEqual([(item.original_name, item.role) for item in video.resources],
                         [("IMG_0420.MOV", "original"), ("img_0420.xmp", "xmp")])
        self.assertEqual(photo.resources[0].sha256, hashlib.sha256(b"photo fixture").hexdigest())
        self.assertFalse(self.archive.exists())

    def test_archive_retries_and_restores_the_exact_bytes(self):
        data = b"synthetic master"
        sidecar = b"unchanged XMP"
        (self.export / "capture.mov").write_bytes(data)
        (self.export / "capture.xmp").write_bytes(sidecar)
        with ObjectStore.synthetic(self.archive) as store:
            plan = archive_ingest(self.export, store)
            self.assertEqual(plan, archive_ingest(self.export, store))
            self.assertEqual(plan, plan_ingest(self.export))
            (manifest,) = plan.manifests
            self.assertEqual(list(store.iter_manifests()), [manifest])
            self.assertEqual(len(list((self.archive / "objects").iterdir())), 2)
            store.restore(manifest.resources[0], self.output)
            self.assertEqual(self.output.read_bytes(), data)
            self.assertEqual(store.read_resource(manifest.resources[1], 100), sidecar)
        self.assertEqual((self.export / "capture.mov").read_bytes(), data)

    def test_ambiguous_originals_or_companions_fail_before_writing(self):
        (self.export / "capture.mov").write_bytes(b"video fixture")
        with ObjectStore.synthetic(self.archive) as store:
            for name in ("capture.dng", "capture.heic"):
                with self.subTest(name=name):
                    extra = self.export / name
                    extra.write_bytes(b"ambiguous sibling")
                    with self.assertRaisesRegex(SafetyError, "ambiguous"):
                        archive_ingest(self.export, store)
                    extra.unlink()
            self.assertEqual(list(self.archive.iterdir()), [])

    def test_symlinks_and_nonregular_sources_are_rejected(self):
        master = self.export / "capture.mov"
        master.symlink_to(self.output)
        with self.assertRaisesRegex(SafetyError, "regular file"):
            plan_ingest(self.export)
        master.unlink()
        os.mkfifo(master)
        with self.assertRaisesRegex(SafetyError, "regular file"):
            plan_ingest(self.export)

    def test_same_directory_cannot_be_used_for_input_and_archive(self):
        with ObjectStore.synthetic(self.export) as store:
            with self.assertRaisesRegex(SafetyError, "must differ"):
                archive_ingest(self.export, store)

    def test_empty_plan_cannot_be_reported_as_archived(self):
        self.assertEqual(plan_ingest(self.export).manifests, ())
        with ObjectStore.synthetic(self.archive) as store:
            with self.assertRaisesRegex(SafetyError, "no supported originals"):
                archive_ingest(self.export, store)
            self.assertEqual(list(self.archive.iterdir()), [])

    def test_interrupted_input_replacement_leaves_no_manifest(self):
        original = self.export / "capture.mov"
        original.write_bytes(b"old capture")
        with ObjectStore.synthetic(self.archive) as store:
            put = store.put_resource

            def replace_during_copy(resource, stream):
                put(resource, stream)
                replacement = self.export / "replacement"
                replacement.write_bytes(b"new capture")
                replacement.replace(original)

            with patch.object(store, "put_resource", side_effect=replace_during_copy):
                with self.assertRaisesRegex(SafetyError, "changed"):
                    archive_ingest(self.export, store)
            self.assertFalse((self.archive / "manifests").exists())
            plan = archive_ingest(self.export, store)
            self.assertEqual(plan.manifests[0].resources[0].sha256,
                             hashlib.sha256(b"new capture").hexdigest())
            self.assertEqual(original.read_bytes(), b"new capture")

    def _write_photos_export(self, *, asset_id="apple-photos:" + "a" * 64,
                             metadata=None, original_name="旧相片.HEIC"):
        data = b"synthetic native Photos export"
        if metadata is None:
            metadata = {
                "source": "apple-photos", "kind": "photo", "uti": "public.heic",
                "photos_creation_date": "2021-04-23T17:14:22Z",
            }
        resource = Resource(hashlib.sha256(data).hexdigest(), len(data), original_name, "original")
        manifest = Manifest(asset_id, (resource,), metadata)
        (self.export / "manifest.json").write_bytes(manifest.encode())
        (self.export / "original").write_bytes(data)
        return manifest, data

    def test_photos_export_preserves_supported_metadata_and_restores_exact_bytes(self):
        expected, data = self._write_photos_export()
        with ObjectStore.synthetic(self.archive) as store:
            manifest = archive_photos_export(self.export, store)
            self.assertEqual(manifest, expected)
            self.assertEqual(list(store.iter_manifests()), [expected])
            store.restore(manifest.resources[0], self.output)
        self.assertEqual(self.output.read_bytes(), data)

    def test_photos_export_does_not_archive_raw_identifiers_or_extra_metadata(self):
        known = {"source": "apple-photos", "kind": "photo", "uti": "public.heic"}
        cases = {
            "raw identifier": {"asset_id": "apple-photos:raw-local-id/L0/001"},
            "extra metadata": {"metadata": {**known, "localIdentifier": "raw-id"}},
            "missing UTI": {"metadata": {"source": "apple-photos", "kind": "photo"}},
            "invalid UTI": {"metadata": {**known, "uti": ["public.heic"]}},
            "non-UTC date": {"metadata": {**known, "photos_creation_date": "2024-11-08"}},
            "invalid date": {"metadata": {**known, "photos_creation_date": "2024-02-30T12:00:00Z"}},
        }
        with ObjectStore.synthetic(self.archive) as store:
            for case, changes in cases.items():
                with self.subTest(case=case):
                    self._write_photos_export(**changes)
                    with self.assertRaises(SafetyError):
                        archive_photos_export(self.export, store)
                    self.assertEqual(list(self.archive.iterdir()), [])

    def test_photos_export_rejects_an_oversized_descriptor_before_writing(self):
        manifest, _ = self._write_photos_export()
        (self.export / "manifest.json").write_bytes(
            b" " * MAX_PHOTOS_DESCRIPTOR_BYTES + manifest.encode(),
        )
        with ObjectStore.synthetic(self.archive) as store:
            with self.assertRaisesRegex(SafetyError, "too large"):
                archive_photos_export(self.export, store)
            self.assertEqual(list(self.archive.iterdir()), [])

    def test_photos_export_rejects_an_unencodable_filename_before_writing(self):
        name = "IMG_0020.HEIC"
        manifest, _ = self._write_photos_export(original_name=name)
        (self.export / "manifest.json").write_bytes(
            manifest.encode().replace(name.encode(), b"\x5cud800.HEIC"),
        )
        with ObjectStore.synthetic(self.archive) as store:
            with self.assertRaisesRegex(SafetyError, "Invalid Photos export descriptor"):
                archive_photos_export(self.export, store)
            self.assertEqual(list(self.archive.iterdir()), [])

    def test_photos_export_rejects_changed_bytes_even_with_original_size(self):
        _, data = self._write_photos_export()
        (self.export / "original").write_bytes(b"x" * len(data))
        with ObjectStore.synthetic(self.archive) as store:
            with self.assertRaisesRegex(SafetyError, "recorded checksum"):
                archive_photos_export(self.export, store)
            self.assertEqual(list(self.archive.iterdir()), [])
