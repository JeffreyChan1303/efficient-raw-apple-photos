import io
import hashlib
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from efficient_raw_photos.cli import main
from efficient_raw_photos.model import Manifest, Resource, SafetyError
from efficient_raw_photos.s3 import S3Archive
from efficient_raw_photos.storage import ObjectStore
from efficient_raw_photos.viewing_copy import ViewingCopyResult
from test_recovery import MemoryS3


class MvpCliTests(unittest.TestCase):
    def run_command(self, *arguments):
        with redirect_stdout(io.StringIO()) as output:
            status = main(arguments)
        return status, json.loads(output.getvalue())

    def test_plan_archive_and_restore_a_generated_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "export"
            source.mkdir()
            original = b"generated fixture bytes"
            (source / "test.mov").write_bytes(original)
            (source / "test.xmp").write_text("<fixture/>")
            config = root / "config.json"
            config.write_text(json.dumps({
                "volume_uuid": "test-volume", "mount_path": "/Volumes/test",
            }))
            archive = root / "archive"
            source_option = ("--source-folder", str(source))

            with patch.object(ObjectStore, "on_volume",
                              side_effect=lambda _: ObjectStore.synthetic(archive)) as open_volume:
                status, plan = self.run_command("ingest-plan", *source_option)
                self.assertEqual(status, 0)
                self.assertEqual(plan["assets"], 1)
                open_volume.assert_not_called()
                self.assertFalse(archive.exists())
                archive_args = ("archive-local", "--config", str(config), *source_option)
                status, result = self.run_command(*archive_args)
                self.assertEqual(status, 0)
                self.assertEqual(result["manifest_ids"], plan["manifest_ids"])
                self.assertEqual(self.run_command(*archive_args), (status, result))
                manifest = archive / "manifests" / (plan["manifest_ids"][0] + ".json")
                destination = root / "recovered.mov"
                status, restored = self.run_command(
                    "restore-local", "--config", str(config), "--manifest", str(manifest),
                    "--resource-index", "0", "--destination", str(destination),
                )
            self.assertEqual(status, 0)
            self.assertEqual(restored["bytes_verified"], len(original))
            self.assertEqual(destination.read_bytes(), original)

    def test_restore_local_resolves_only_the_requested_manifest_id(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            archive, other_archive = root / "archive", root / "other"
            data = b"generated restore fixture"
            resource = Resource(hashlib.sha256(data).hexdigest(), len(data), "video.mov", "original")
            manifest = Manifest("fixture:video", (resource,), {})
            with ObjectStore.synthetic(archive) as store:
                store.put_resource(resource, io.BytesIO(data))
                store.put_manifest(manifest)
            other_archive.mkdir()
            manifests = archive / "manifests"
            (manifests / ("0" * 64 + ".json")).write_bytes(b"unrelated corrupt manifest")
            destination = root / "restored.mov"

            def restore(manifest_id=manifest.identifier, stage=archive):
                return self.run_command("restore-local", "--staging-dir", str(stage),
                                        "--manifest-id", manifest_id, "--resource-index", "0",
                                        "--destination", str(destination))

            self.assertEqual(restore(), (0, {"event": "local_restore_verified",
                                             "bytes_verified": len(data)}))
            self.assertEqual(destination.read_bytes(), data)
            destination.unlink()
            self.assertEqual(restore(stage=other_archive)[0], 1)
            self.assertEqual(restore("../" + manifest.identifier)[0], 1)

            manifest_path = manifests / (manifest.identifier + ".json")
            manifest_path.write_bytes(b"corrupt selected manifest")
            self.assertEqual(restore()[0], 1)
            manifest_path.unlink()
            outside = root / "outside.json"
            outside.write_bytes(manifest.encode())
            manifest_path.symlink_to(outside)
            self.assertEqual(restore()[0], 1)
            self.assertFalse(destination.exists())

    def test_restore_local_manifest_arguments_are_mutually_exclusive(self):
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit) as failure:
            main(("restore-local", "--manifest", "file.json", "--manifest-id", "0" * 64))
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("not allowed with argument", error.getvalue())

    def test_viewing_copy_reports_only_verification_results_and_byte_counts(self):
        with patch("efficient_raw_photos.cli.create_viewing_copy",
                   return_value=ViewingCopyResult(400, 100, True, False)) as create:
            status, result = self.run_command(
                "viewing-copy", "--source-video", "original.mov", "--destination", "viewing.mov",
            )
        self.assertEqual(status, 0)
        create.assert_called_once_with(Path("original.mov"), Path("viewing.mov"))
        self.assertEqual(result, {
            "event": "viewing_copy_created", "original_bytes": 400, "viewing_bytes": 100,
            "capture_date_verified": True, "location_verified": False,
        })

    def test_photos_export_archives_single_original_and_rejects_corrupt_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            bundle, stage = root / "photos-export", root / "stage"
            bundle.mkdir()
            stage.mkdir()
            data = b"synthetic HEIC export"
            sha = hashlib.sha256(data).hexdigest()
            manifest = Manifest("apple-photos:" + "a" * 64,
                                (Resource(sha, len(data), "Original.HEIC", "original"),),
                                {"source": "apple-photos", "kind": "photo", "uti": "public.heic"})
            (bundle / "manifest.json").write_bytes(manifest.encode())
            original = bundle / "original"
            original.write_bytes(b"x" * len(data))
            args = ("archive-photos-export", "--source-folder", str(bundle), "--staging-dir", str(stage))
            self.assertEqual(self.run_command(*args)[0], 1)
            self.assertEqual(list(stage.iterdir()), [])

            original.write_bytes(data)
            status, result = self.run_command(*args)
            self.assertEqual(status, 0)
            self.assertEqual(result["event"], "photos_export_archived")
            self.assertEqual(result["manifest_id"], manifest.identifier)
            self.assertEqual(result["independent_backups"], 0)
            self.assertEqual(self.run_command(*args), (status, result))
            restored = root / "recovered.HEIC"
            manifest_path = stage / "manifests" / (manifest.identifier + ".json")
            self.assertEqual(self.run_command("restore-local", "--staging-dir", str(stage),
                                              "--manifest", str(manifest_path), "--resource-index", "0",
                                              "--destination", str(restored))[0], 0)
            self.assertEqual(restored.read_bytes(), data)
            self.assertEqual(original.read_bytes(), data)
            original.unlink()
            original.symlink_to(restored)
            self.assertEqual(self.run_command(*args)[0], 1)

    def test_archive_video_verifies_original_and_sidecar_before_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, stage, viewing = (root / name for name in ("export", "stage", "viewing"))
            for folder in (source, stage, viewing):
                folder.mkdir()
            video = source / "clip.MP4"
            original = b"generated original video"
            video.write_bytes(original)
            (source / "clip.XMP").write_bytes(b"<fixture/>")
            (source / "different.mov").write_bytes(b"not selected")
            options = ("archive-video", "--source-video", str(video), "--staging-dir", str(stage),
                       "--viewing-dir", str(viewing))

            with patch("efficient_raw_photos.cli.create_viewing_copy",
                       side_effect=SafetyError("Unsupported color profile")):
                status, failed = self.run_command(*options)
            self.assertEqual(status, 1)
            self.assertEqual(failed["event"], "original_archived_viewing_copy_failed")
            self.assertEqual(failed["viewing_status"], "failed")
            self.assertEqual(failed["independent_backups"], 0)
            self.assertNotIn("viewing_file", failed)
            self.assertEqual(failed["resources_verified"], 2)
            self.assertEqual(list(viewing.iterdir()), [])

            manifest = stage / "manifests" / (failed["manifest_id"] + ".json")
            restored = root / "restored.mp4"
            status, _ = self.run_command("restore-local", "--staging-dir", str(stage),
                                         "--manifest", str(manifest), "--resource-index", "0",
                                         "--destination", str(restored))
            self.assertEqual(status, 0)
            self.assertEqual(restored.read_bytes(), original)
            self.assertEqual(video.read_bytes(), original)

            with patch("efficient_raw_photos.cli.create_viewing_copy",
                       return_value=ViewingCopyResult(len(original), 8, True, False)) as encode:
                status, result = self.run_command(*options)
            self.assertEqual(status, 0)
            self.assertEqual(result["event"], "video_archived")
            self.assertEqual(result["viewing_status"], "created")
            self.assertEqual(result["independent_backups"], 0)
            self.assertEqual(result["manifest_id"], failed["manifest_id"])
            self.assertEqual(len(list((stage / "manifests").iterdir())), 1)
            digest = hashlib.sha256(original).hexdigest()
            self.assertEqual(result["viewing_file"], f"{digest}.mov")
            encode.assert_called_once_with(video, viewing / f"{digest}.mov",
                                           expected_sha256=digest, apple_log_lut=None)

    def test_archive_only_skips_conversion_and_restores_the_original(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, stage = root / "export", root / "stage"
            source.mkdir()
            stage.mkdir()
            video = source / "efficient.mp4"
            data = b"generated original video"
            video.write_bytes(data)
            options = ("archive-video", "--source-video", str(video), "--staging-dir", str(stage),
                       "--archive-only")
            with patch("efficient_raw_photos.cli.create_viewing_copy") as encode:
                status, result = self.run_command(*options)
                self.assertEqual(self.run_command(*options), (status, result))
                encode.assert_not_called()
            self.assertEqual(status, 0)
            self.assertEqual(result, {
                "event": "video_archived", "manifest_id": result["manifest_id"],
                "resource_index": 0, "resources_verified": 1, "original_bytes": len(data),
                "archive_target": "staging", "viewing_status": "skipped", "independent_backups": 0,
            })
            manifest = stage / "manifests" / (result["manifest_id"] + ".json")
            restored = root / "restored.mp4"
            status, _ = self.run_command(
                "restore-local", "--staging-dir", str(stage), "--manifest", str(manifest),
                "--resource-index", str(result["resource_index"]), "--destination", str(restored),
            )
            self.assertEqual(status, 0)
            self.assertEqual(restored.read_bytes(), data)
            self.assertEqual(video.read_bytes(), data)

    def test_archive_only_rejects_conversion_options_and_other_commands(self):
        for options in (("archive-video", "--archive-only", "--viewing-dir", "copies"),
                        ("archive-video", "--archive-only", "--apple-log-lut", "log.cube"),
                        ("viewing-copy", "--archive-only")):
            with self.subTest(options=options), redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as failure:
                    main(options)
                self.assertEqual(failure.exception.code, 2)
                self.assertIn("--archive-only", error.getvalue())

    def test_viewing_copy_uses_verified_archive_after_export_is_gone(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            stage, viewing = root / "stage", root / "viewing"
            stage.mkdir()
            viewing.mkdir()
            original = root / "clip.mov"
            data = b"video bytes for a verified archive"
            original.write_bytes(data)
            status, archived = self.run_command(
                "archive-video", "--source-video", str(original), "--staging-dir", str(stage), "--archive-only",
            )
            self.assertEqual(status, 0)
            original.unlink()
            sha = hashlib.sha256(data).hexdigest()
            manifest = stage / "manifests" / (archived["manifest_id"] + ".json")
            args = ("viewing-copy", "--staging-dir", str(stage), "--manifest", str(manifest),
                    "--resource-index", "0", "--viewing-dir", str(viewing))

            def encode(source, destination, *, expected_sha256):
                self.assertEqual(source.read_bytes(), data)
                self.assertEqual(expected_sha256, sha)
                self.assertEqual(destination, viewing / f"{sha}.mov")
                destination.write_bytes(b"copy")
                return ViewingCopyResult(len(data), 4, True, False)

            with patch("efficient_raw_photos.cli.create_viewing_copy", side_effect=encode) as encoder:
                status, result = self.run_command(*args)
                self.assertEqual(status, 0)
                self.assertEqual(result["viewing_bytes"], 4)
                self.assertEqual(list(viewing.iterdir()), [viewing / f"{sha}.mov"])
                self.assertEqual(self.run_command(*args)[0], 1)
                encoder.assert_called_once()
                (viewing / f"{sha}.mov").unlink()
                (stage / "objects" / sha).write_bytes(b"x" * len(data))
                self.assertEqual(self.run_command(*args)[0], 1)
                encoder.assert_called_once()
            self.assertEqual(list(viewing.iterdir()), [])

    def test_staging_can_replicate_and_restore_through_the_cloud_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "export"
            source.mkdir()
            stage = root / "stage"
            stage.mkdir()
            original = source / "fixture.mov"
            data = b"generated fixture"
            original.write_bytes(data)
            status, staged = self.run_command(
                "archive-local", "--source-folder", str(source), "--staging-dir", str(stage),
            )
            self.assertEqual(status, 0)
            self.assertEqual(staged["independent_backups"], 0)
            self.assertEqual(staged["event"], "staged_archive_verified")
            manifest = stage / "manifests" / (staged["manifest_ids"][0] + ".json")
            with patch("efficient_raw_photos.cli.create_viewing_copy",
                       return_value=ViewingCopyResult(400, 100, True, True)) as create:
                status, _ = self.run_command(
                    "viewing-copy", "--source-video", str(original), "--viewing-dir", str(root),
                    "--manifest", str(manifest), "--resource-index", "0",
                )
                self.assertEqual(status, 0)
                digest = hashlib.sha256(data).hexdigest()
                create.assert_called_once_with(original, root / f"{digest}.mov", expected_sha256=digest)
            client = MemoryS3()
            archive = S3Archive(client, "sample-bucket", "000000000000", approved=True)
            aws = ("--s3-bucket", archive.bucket, "--s3-owner", archive.owner, "--approve-aws")
            with patch("efficient_raw_photos.cli._open_cloud_archive") as open_cloud:
                open_cloud.return_value.__enter__.return_value = archive
                status, uploaded = self.run_command(
                    "replicate-cloud", "--staging-dir", str(stage), "--manifest", str(manifest),
                    "--upload-journal", str(root / "upload.sqlite"), *aws,
                )
                self.assertEqual(status, 0)
                self.assertEqual(uploaded["event"], "cloud_upload_verified")
                target = root / "restored.mov"
                arguments = (
                    "restore-cloud", "--recovery-id", uploaded["recovery_id"],
                    "--recovery-version", uploaded["recovery_version"],
                    "--resource-index", "0", "--destination", str(target), *aws,
                )
                self.assertEqual(self.run_command(*arguments), (0, {"event": "restore-requested"}))
                key = "objects/" + hashlib.sha256(data).hexdigest()
                client.objects[key][0]["Restore"] = (
                    'ongoing-request="false", expiry-date="Fri, 01 Jan 2100 00:00:00 GMT"'
                )
                self.assertEqual(self.run_command(*arguments),
                                 (0, {"event": "restored-from-s3", "bytes_verified": len(data)}))
                self.assertEqual(target.read_bytes(), data)
