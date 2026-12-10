import http.client
import io
import tempfile
import threading
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from archive_dashboard import create_server, demo_inventory, inventory
from efficient_raw_photos.model import Manifest, Resource
from efficient_raw_photos.storage import ObjectStore


class DashboardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.viewing_dir = Path(temporary.name)
        videos = demo_inventory()
        self.video = next(item for item in videos if item.resource.original_name == "Coastline.mov")
        self.file = self.viewing_dir / f"{self.video.resource.sha256}.mov"
        self.media_url = f"/viewing/{self.file.name}"
        self.file.write_bytes(b"abcdefgh")
        self.start_server(videos, demo=True, viewing_dir=self.viewing_dir)

    def start_server(self, *args, **options):
        self.server = create_server(0, *args, **options)
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, headers=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port,
                                                timeout=5)) as client:
            client.request(method, path, headers=headers or {})
            response = client.getresponse()
            return response.status, dict(response.headers), response.read()

    def get(self, path, headers=None):
        return self.request("GET", path, headers)

    def test_search_shows_recorded_s3_version_for_matching_video(self):
        status, _, body = self.get("/?q=coast")
        self.assertEqual(status, 200)
        self.assertIn(b"Sample inventory", body)
        self.assertIn(b"Coastline.mov", body)
        self.assertIn(b"demo-v1", body)
        self.assertIn(b"A cloud restore checks whether the file can be recovered.", body)
        self.assertIn(b"Manifest recorded", body)
        self.assertNotIn(b"Download verified original", body)
        self.assertIn(self.media_url.encode(), body)
        self.assertIn(b"<dt>Viewing copy size</dt><dd>8 bytes</dd>", body)
        self.assertIn(b"<dt>Potential space savings</dt>", body)
        self.assertNotIn(b"Weekend hike.mov", body)
        self.assertNotIn(b"<script>", self.get("/?q=%3Cscript%3E")[2])

    def test_only_known_regular_viewing_files_can_be_streamed(self):
        status, headers, body = self.get(self.media_url, {"Range": "bytes=2-4"})
        self.assertEqual((status, headers["Content-Range"], body), (206, "bytes 2-4/8", b"cde"))
        self.assertEqual(self.get(self.media_url, {"Range": "bytes=-3"})[2], b"fgh")
        self.assertEqual(self.get(self.media_url, {"Range": "bytes=100-"})[0], 416)
        self.assertEqual(self.get("/viewing/" + "a" * 64 + ".mov")[0], 404)
        self.file.unlink()
        private = self.viewing_dir / "other.mov"
        private.write_bytes(b"not approved")
        self.file.symlink_to(private)
        self.assertEqual(self.get(self.media_url)[0], 404)
        self.assertNotIn(b"Download viewing copy", self.get("/?q=coast")[2])
        self.assertIn(b"0 of 3 videos", self.get("/?collection=viewing")[2])

    def test_download_uses_a_readable_filename_and_serves_only_the_viewing_copy(self):
        url = f"/download/{self.video.identifier}"
        status, headers, body = self.get(url)
        self.assertEqual((status, body), (200, b"abcdefgh"))
        self.assertIn("filename*=UTF-8''Coastline-viewing.mov", headers["Content-Disposition"])
        self.assertNotIn("Content-Disposition", self.get(self.media_url)[1])
        self.assertEqual(self.get("/download/" + "a" * 64 + ":0")[0], 404)
        self.file.unlink()
        self.assertEqual(self.get(url)[0], 404)

    def test_dashboard_refuses_non_loopback_host_header(self):
        self.assertEqual(self.get("/", {"Host": "example.test"})[0], 403)

    def test_collections_and_size_sort_preserve_the_selected_video(self):
        body = self.get("/?collection=s3&sort=size&direction=desc&selected="
                        + self.video.identifier)[2]
        self.assertIn(b'aria-sort="descending"', body)
        self.assertIn(b"2 of 3 videos", body)
        self.assertLess(body.index(b"Coastline.mov"), body.index(b"City at dusk.mov"))
        self.assertIn(b"<h2>Coastline.mov</h2>", body)
        self.assertNotIn(b"Weekend hike.mov", body)

    def test_without_viewing_copy_collection_excludes_downloadable_copies(self):
        body = self.get("/?collection=without-viewing")[2]
        self.assertIn(b"2 of 3 videos", body)
        self.assertIn(b"Weekend hike.mov", body)
        self.assertIn(b"Viewing copies are optional.", body)
        self.assertNotIn(b"Coastline.mov", body)
        self.assertNotIn(b"Download viewing copy", body)

    def test_photo_inventory_uses_export_metadata_and_original_resource_roles(self):
        def manifest(name, uti, *, role="original", kind="photo"):
            resource = Resource(sha256(name.encode()).hexdigest(), 1, name, role)
            return Manifest(f"apple-photos:{name}", (resource,), {
                "source": "apple-photos", "kind": kind, "uti": uti,
            })

        legacy = Resource(sha256(b"legacy").hexdigest(), 1, "Legacy.DNG", "original")
        items = inventory((
            manifest("Capture.HEIC", "public.heic"),
            manifest("Capture.JPG", "public.jpeg"),
            manifest("Capture", "public.png"),
            manifest("Sidecar.HEIC", "public.heic", role="xmp"),
            manifest("Wrong.HEIC", "public.heic", kind="video"),
            Manifest("folder-export:legacy", (legacy,), {"source": "folder-export"}),
        ))
        self.assertEqual({item.resource.original_name: item.photo_extension for item in items}, {
            "Capture.HEIC": ".heic", "Capture.JPG": ".jpg", "Capture": ".png", "Legacy.DNG": ".dng",
        })

    def test_archived_photo_can_be_checked_and_downloaded_but_has_no_video_preview(self):
        archive_dir = self.viewing_dir / "archive"
        archive_dir.mkdir()
        data = b"full-quality photo original"
        photo = Resource(sha256(data).hexdigest(), len(data), "Portrait.HEIC", "original")
        photo_manifest = Manifest("apple-photos:portrait", (photo,), {
            "source": "apple-photos", "kind": "photo", "uti": "public.heic",
        })
        video_data = b"test video original"
        video = Resource(sha256(video_data).hexdigest(), len(video_data), "Recording.mov", "original")
        with ObjectStore.in_staging_directory(archive_dir) as store:
            store.put_resource(photo, io.BytesIO(data))
            store.put_manifest(photo_manifest)
            store.put_resource(video, io.BytesIO(video_data))
            store.put_manifest(Manifest("demo:video", (video,), {}))
        (self.viewing_dir / f"{photo.sha256}.mov").write_bytes(b"unrelated viewing file")
        self.start_server(archive_dir=archive_dir, viewing_dir=self.viewing_dir)

        _, _, page = self.get("/?collection=photos")
        self.assertIn(b"1 of 1 photos", page)
        self.assertIn(b"<h2>Portrait.HEIC</h2>", page)
        self.assertIn(b"Archived photo original", page)
        self.assertIn(b"Download verified original", page)
        self.assertNotIn(b"Download viewing copy", page)
        self.assertNotIn(b"Recording.mov", page)
        self.assertNotIn(b"Portrait.HEIC", self.get("/?collection=without-viewing")[2])
        self.assertNotIn(b"Portrait.HEIC", self.get("/?collection=videos")[2])
        self.assertEqual(self.get(f"/viewing/{photo.sha256}.mov")[0], 404)
        self.assertEqual(self.get(f"/download/{photo_manifest.identifier}:0")[0], 404)

        origin = {"Origin": f"http://127.0.0.1:{self.server.server_port}"}
        suffix = f"/{photo_manifest.identifier}:0"
        status, _, body = self.request("POST", "/verify" + suffix, origin)
        self.assertEqual(status, 200)
        self.assertIn(b"Portrait.HEIC matches the archive manifest", body)
        status, headers, body = self.request("POST", "/restore" + suffix, origin)
        self.assertEqual((status, body), (200, data))
        self.assertIn("filename*=UTF-8''Portrait.HEIC", headers["Content-Disposition"])

        (archive_dir / "objects" / photo.sha256).write_bytes(b"x" * len(data))
        status, headers, _ = self.request("POST", "/restore" + suffix, origin)
        self.assertEqual(status, 409)
        self.assertNotIn("Content-Disposition", headers)

    def test_local_inventory_picks_up_a_new_archive_without_restarting(self):
        archive_dir = self.viewing_dir / "archive"
        archive_dir.mkdir()
        self.start_server(archive_dir=archive_dir, viewing_dir=self.viewing_dir)
        self.assertIn(b"0 of 0 videos", self.get("/")[2])
        data = b"test archive original"
        resource = Resource(sha256(data).hexdigest(), len(data), "Recorded.mov", "original")
        with ObjectStore.in_staging_directory(archive_dir) as store:
            store.put_resource(resource, io.BytesIO(data))
            store.put_manifest(Manifest("demo:recorded", (resource,), {}))
        (self.viewing_dir / f"{resource.sha256}.mov").write_bytes(b"preview")
        status, _, body = self.get("/?collection=viewing")
        self.assertEqual(status, 200)
        self.assertIn(b"<h2>Recorded.mov</h2>", body)
        self.assertIn(b"Download viewing copy", body)
        self.assertIn(b"Check the copy on your iPhone", body)
        self.assertIn(b"Keep the original in Photos throughout the pilot.", body)

    def test_original_download_verifies_archive_bytes_and_requires_a_same_origin_post(self):
        archive_dir = self.viewing_dir / "archive"
        archive_dir.mkdir()
        data = b"verified local original"
        resource = Resource(sha256(data).hexdigest(), len(data), "Recording.mp4", "original")
        manifest = Manifest("demo:restore", (resource,), {})
        with ObjectStore.in_staging_directory(archive_dir) as store:
            store.put_resource(resource, io.BytesIO(data))
            store.put_manifest(manifest)
        self.start_server(archive_dir=archive_dir)
        original_url = f"/restore/{manifest.identifier}:0"
        verify_url = f"/verify/{manifest.identifier}:0"
        origin = {"Origin": f"http://127.0.0.1:{self.server.server_port}"}
        inspector = self.get("/")[2]
        self.assertIn(b"Local file found, checksum checked at download", inspector)
        self.assertIn(b"Download verified original", inspector)
        self.assertIn(b"Check checksum", inspector)
        self.assertEqual(self.get(verify_url)[0], 404)
        self.assertEqual(self.request("POST", verify_url, {"Origin": "https://other.test"})[0], 403)
        status, headers, body = self.request("POST", verify_url, origin)
        self.assertEqual(status, 200)
        self.assertNotIn("Content-Disposition", headers)
        self.assertIn(b"Local original verified", body)
        self.assertIn(b"Checked 23 bytes against its SHA-256 checksum.", body)
        self.assertEqual(self.get(original_url)[0], 404)
        self.assertEqual(self.request("POST", original_url)[0], 403)
        self.assertEqual(self.request("POST", original_url, {"Origin": "https://other.test"})[0], 403)
        self.assertEqual(self.request("POST", original_url[:-1] + "1", origin)[0], 404)
        status, headers, body = self.request("POST", original_url, origin)
        self.assertEqual((status, body), (200, data))
        self.assertIn("filename*=UTF-8''Recording.mp4", headers["Content-Disposition"])
        archived_object = archive_dir / "objects" / resource.sha256
        archived_object.write_bytes(b"x" * len(data))
        status, headers, body = self.request("POST", original_url, origin)
        self.assertEqual(status, 409)
        self.assertNotIn("Content-Disposition", headers)
        self.assertIn(b"If you have another backup, recover the original from that copy.", body)
        self.assertIn(f'href="/?selected={manifest.identifier}%3A0"'.encode(), body)
        status, headers, body = self.request("POST", verify_url, origin)
        self.assertEqual(status, 409)
        self.assertNotIn("Content-Disposition", headers)
        self.assertNotIn(b"Local original verified", body)

        archived_object.write_bytes(b"truncated")
        inspector = self.get("/")[2]
        self.assertIn(b"Local file size differs from the manifest", inspector)
        self.assertNotIn(b"Download verified original", inspector)

        archived_object.unlink()
        inspector = self.get("/")[2]
        self.assertIn(b"Manifest found, local file missing", inspector)
        self.assertNotIn(b"Download verified original", inspector)
        status, _, body = self.request("POST", original_url, origin)
        self.assertEqual(status, 404)
        self.assertIn(b"Reconnect the archive drive or recover from another backup.", body)
