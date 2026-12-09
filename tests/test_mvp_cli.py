import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from efficient_raw_photos.cli import main
from efficient_raw_photos.storage import ObjectStore
from efficient_raw_photos.viewing_copy import ViewingCopyResult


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
