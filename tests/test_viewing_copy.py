import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from efficient_raw_photos import viewing_copy
from efficient_raw_photos.model import SafetyError


def probe_metadata(*, codec="prores", gps="+42.0123-071.0345/", rotation=-90, transfer="bt709"):
    tags = {"com.apple.quicktime.creationdate": "2018-04-05T16:05:01-0400"}
    if gps is not None:
        tags["com.apple.quicktime.location.ISO6709"] = gps
    return {
        "format": {"duration": "12.010", "tags": tags},
        "streams": [
            {
                "codec_type": "video", "codec_name": codec, "width": 1920, "height": 1080,
                "color_space": "bt709", "color_primaries": "bt709", "color_transfer": transfer,
                "side_data_list": [{"rotation": rotation}],
            },
            {"codec_type": "audio", "codec_name": "aac", "channels": 2},
        ],
    }


class ViewingCopyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.source = self.root / "original.mov"
        self.destination = self.root / "small.mov"
        self.source.write_bytes(b"synthetic-original" * 25)
        self.original_metadata = probe_metadata()
        self.viewing_metadata = probe_metadata(codec="hevc", gps="+42.01230-071.03450/")
        self.encoder_error = False
        self.change_source = False
        self.output_conflict = False
        for fake in [
            patch.object(viewing_copy.shutil, "which", side_effect=lambda tool: f"/tools/{tool}"),
            patch.object(viewing_copy.subprocess, "run", side_effect=self.run_tool),
        ]:
            fake.start()
            self.addCleanup(fake.stop)

    def run_tool(self, args, **kwargs):
        if args[0] == "/tools/ffprobe":
            metadata = self.original_metadata if Path(args[-1]) == self.source else self.viewing_metadata
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(metadata).encode())
        self.assertEqual(args[0], "/tools/ffmpeg")
        self.assertIn("-map_metadata", args)
        self.assertIn("hvc1", args)
        self.assertIn("-n", args)
        Path(args[-1]).write_bytes(b"synthetic HEVC")
        if self.encoder_error:
            raise subprocess.CalledProcessError(1, args)
        if self.change_source:
            self.source.write_bytes(b"changed")
        if self.output_conflict:
            self.destination.write_bytes(b"another process")
        return subprocess.CompletedProcess(args, 0)

    def test_publishes_only_smaller_and_verified_copy(self):
        result = viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertEqual(result.original_bytes, self.source.stat().st_size)
        self.assertEqual(result.viewing_bytes, self.destination.stat().st_size)
        self.assertTrue(result.capture_date_verified)
        self.assertTrue(result.location_verified)
        self.assertEqual(sorted(self.root.iterdir()), [self.source, self.destination])

    def test_rejects_a_different_source_for_a_manifest_linked_copy(self):
        with self.assertRaisesRegex(SafetyError, "does not match"):
            viewing_copy.create_viewing_copy(
                self.source, self.destination, expected_sha256="0" * 64,
            )
        self.assertFalse(self.destination.exists())

    def test_apple_log_requires_explicit_lut_and_publishes_verified_sdr(self):
        self.original_metadata["streams"][0].update({
            "color_space": "bt2020nc", "color_primaries": "bt2020",
            "color_transfer": "unknown", "color_range": "tv",
        })
        lut = self.root / "apple-log.cube"
        lut.write_text("LUT_3D_SIZE 2\n")
        with self.assertRaisesRegex(SafetyError, "only tagged Rec. 709"):
            viewing_copy.create_viewing_copy(self.source, self.destination)

        def encode(source, output, table, encoder):
            self.assertEqual((source, table, encoder), (self.source, lut, "/tools/ffmpeg"))
            output.write_bytes(b"synthetic converted HEVC")

        with patch.object(viewing_copy, "_encode_apple_log", side_effect=encode) as encoder:
            result = viewing_copy.create_viewing_copy(self.source, self.destination, apple_log_lut=lut)
        encoder.assert_called_once()
        self.assertTrue(result.capture_date_verified)
        self.assertTrue(result.location_verified)

    def test_apple_log_encoder_requires_matching_native_marker(self):
        with patch.object(viewing_copy.subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 0, stdout=b"com.apple.widegamut.apple-log2\n",
        )) as run:
            with self.assertRaisesRegex(SafetyError, "not confirmed"):
                viewing_copy._encode_apple_log(
                    self.source, self.destination, self.root / "apple-log.cube", "ffmpeg",
                )
        run.assert_called_once()
        self.assertFalse(self.destination.exists())

    def test_existing_destination_and_concurrent_publication_are_not_overwritten(self):
        self.destination.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertEqual(self.destination.read_bytes(), b"existing")
        self.destination.unlink()
        self.output_conflict = True
        with self.assertRaises(FileExistsError):
            viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertEqual(self.destination.read_bytes(), b"another process")
        self.assertFalse(list(self.root.glob(".viewing-*")))

    def test_fails_if_conversion_changes_rotation_date_or_location(self):
        for condition in ("rotation", "date", "location"):
            with self.subTest(condition=condition):
                self.viewing_metadata = probe_metadata(codec="hevc")
                if condition == "rotation":
                    self.viewing_metadata["streams"][0]["side_data_list"] = [{"rotation": 0}]
                elif condition == "date":
                    self.viewing_metadata["format"]["tags"]["com.apple.quicktime.creationdate"] = (
                        "2018-04-05T20:05:01Z"
                    )
                else:
                    self.viewing_metadata["format"]["tags"].pop("com.apple.quicktime.location.ISO6709")
                with self.assertRaises(SafetyError):
                    viewing_copy.create_viewing_copy(self.source, self.destination)
                self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_removes_partial_conversion_on_failure_or_source_change(self):
        self.encoder_error = True
        with self.assertRaisesRegex(SafetyError, "conversion tools failed"):
            viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertEqual(list(self.root.iterdir()), [self.source])
        self.encoder_error = False
        self.change_source = True
        with self.assertRaisesRegex(SafetyError, "source movie changed"):
            viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_reports_when_source_metadata_was_absent(self):
        self.original_metadata = probe_metadata(gps=None)
        self.original_metadata["format"]["tags"].clear()
        result = viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertFalse(result.capture_date_verified)
        self.assertFalse(result.location_verified)

    def test_container_timestamp_is_not_reported_as_capture_date(self):
        original_tags = self.original_metadata["format"]["tags"]
        viewing_tags = self.viewing_metadata["format"]["tags"]
        for tags in (original_tags, viewing_tags):
            tags.pop("com.apple.quicktime.creationdate")
            tags["creation_time"] = "2018-04-05T20:05:01Z"
        result = viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertFalse(result.capture_date_verified)
        self.destination.unlink()
        viewing_tags["creation_time"] = "2019-04-05T20:05:01Z"
        with self.assertRaisesRegex(SafetyError, "container creation time"):
            viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertFalse(self.destination.exists())

    def test_identical_joined_timestamps_are_valid_but_conflicts_are_rejected(self):
        self.assertEqual(viewing_copy._timestamp("2026-11-20T15:20:00Z;2026-11-20T15:20:00.000000Z"),
                         "2026-11-20T15:20:00+00:00")
        with self.assertRaisesRegex(SafetyError, "conflicting capture dates"):
            viewing_copy._timestamp("2026-11-20T15:20:00Z;2026-11-20T16:20:00Z")

    def test_failed_drive_flush_cannot_publish_a_copy(self):
        with patch.object(viewing_copy, "durable", side_effect=OSError("flush failed")):
            with self.assertRaises(OSError):
                viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_refuses_unknown_color_space_before_encoding(self):
        self.original_metadata = probe_metadata(transfer="smpte2084")
        with self.assertRaisesRegex(SafetyError, "Rec. 709 SDR"):
            viewing_copy.create_viewing_copy(self.source, self.destination)
        self.assertEqual(list(self.root.iterdir()), [self.source])


@unittest.skipUnless(
    os.environ.get("ERAP_RUN_MACOS_MEDIA_TESTS") == "1"
    and shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "requires an explicit media test run with ffmpeg and ffprobe",
)
class NativeViewingCopyTest(unittest.TestCase):
    def test_generated_prores_to_hevc(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "synthetic.mov", root / "viewing.mov"
            subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                 "-i", "testsrc2=size=1920x1080:rate=24:duration=2", "-c:v", "prores_ks",
                 "-pix_fmt", "yuv422p10le", "-color_primaries", "bt709",
                 "-color_trc", "bt709", "-colorspace", "bt709", "-threads", "2",
                 "-bsf:v", "prores_metadata=color_primaries=bt709:color_trc=bt709:colorspace=bt709",
                 "-movflags", "use_metadata_tags",
                 "-metadata", "com.apple.quicktime.creationdate=2018-04-05T16:05:01-0400",
                 "-metadata", "com.apple.quicktime.location.ISO6709=+42.0123-071.0345/", str(source)],
                check=True, capture_output=True, timeout=60,
            )
            result = viewing_copy.create_viewing_copy(source, destination)
            self.assertLess(result.viewing_bytes, result.original_bytes)
            self.assertTrue(result.capture_date_verified)
            self.assertTrue(result.location_verified)
