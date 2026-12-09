"""Private, read-only video archive browser."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
from dataclasses import dataclass
from functools import partial
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, urlsplit

from efficient_raw_photos.model import Manifest, Resource
from efficient_raw_photos.recovery import RecoveryRecord, discover_recovery_records
from efficient_raw_photos.s3 import S3Archive, UploadReceipt
from efficient_raw_photos.storage import ObjectStore

ROOT = Path(__file__).resolve().parent
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v"}


@dataclass(frozen=True)
class Video:
    resource: Resource
    local_manifest: bool
    uploads: tuple[UploadReceipt, ...]


def inventory(manifests: Iterable[Manifest] = (),
              records: Iterable[RecoveryRecord] = ()) -> tuple[Video, ...]:
    copies = {manifest.identifier: manifest for manifest in manifests}
    all_manifests = dict(copies)
    receipts = {}
    for record in records:
        identifier = record.manifest.identifier
        all_manifests[identifier] = record.manifest
        for upload in record.uploads:
            receipts.setdefault(identifier, {}).setdefault(upload.key, set()).add(upload)
    videos = []
    for identifier, manifest in all_manifests.items():
        for resource in manifest.resources:
            if Path(resource.original_name).suffix.lower() in VIDEO_EXTENSIONS:
                uploads = receipts.get(identifier, {}).get(resource.key, ())
                videos.append(Video(resource, identifier in copies, tuple(sorted(
                    uploads, key=lambda entry: (entry.bucket, entry.version_id)))))
    return tuple(sorted(videos, key=lambda item: item.resource.original_name.casefold()))


def demo_inventory() -> tuple[Video, ...]:
    originals = (
        ("Coastline.mov", 10_312_922_004), ("City at dusk.mov", 4_840_112_005),
        ("Weekend hike.mov", 738_199_311),
    )
    manifests = []
    records = []
    for index, (name, size) in enumerate(originals):
        resource = Resource(hashlib.sha256(name.encode()).hexdigest(), size, name, "original")
        manifest = Manifest(f"example:{index}", (resource,), {})
        manifests.append(manifest)
        if index < 2:
            record = UploadReceipt("example-photo-archive", resource.key, f"demo-v{index + 1}",
                                   resource.sha256, size)
            records.append(RecoveryRecord(manifest, "000000000000", (record,)))
    return inventory(manifests, records)


def render(videos: tuple[Video, ...], query: str, demo: bool, preview_ids: set[str]) -> str:
    cards = []
    for video in videos:
        resource = video.resource
        if query.casefold() not in resource.original_name.casefold():
            continue
        entries = "".join(
            f"<li>{escape(upload.bucket)} · <code>{escape(upload.version_id)}</code></li>"
            for upload in video.uploads
        )
        storage = f"<ul>{entries}</ul>" if entries else "<p>No S3 receipt found.</p>"
        preview = (
            f'<video controls preload="none" aria-label="Viewing copy of '
            f'{escape(resource.original_name)}" src="/viewing/{resource.sha256}.mov"></video>'
            if resource.sha256 in preview_ids else ""
        )
        size = f"{resource.size / 1e9:,.2f} GB" if resource.size >= 1e9 else f"{resource.size / 1e6:,.1f} MB"
        local = "Local manifest found" if video.local_manifest else "S3 recovery record"
        cards.append(f'<article class="video-card"><h2>{escape(resource.original_name)}</h2>'
                     f'<p class="video-info">{size} · {local}</p>{preview}'
                     f'<details><summary>Archive details</summary>{storage}'
                     f'<p>Original SHA-256<br><code>{resource.sha256}</code></p></details></article>')
    content = "".join(cards) or "<p>No videos match your search.</p>"
    label = "Sample inventory" if demo else "Archive inventory"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Video archive | Photos Archive</title><link rel="stylesheet" href="/styles.css"></head>
<body><header class="masthead"><div class="shell masthead-inner">
<a href="/" class="wordmark"><span class="brand-mark" aria-hidden="true"></span>Photos Archive</a>
<span class="nav-link">Private dashboard</span></div></header>
<main class="shell library">
<h1>Video archive</h1>
<p class="lead">{label}. S3 receipts describe recorded uploads.</p>
<form class="archive-search" action="/" method="get">
<label for="query">Search videos</label>
<div class="signup-fields"><input id="query" name="q" value="{escape(query)}" type="search">
<button type="submit">Search</button></div>
</form>
<p class="video-info">{len(cards)} of {len(videos)} videos</p>
<div class="video-grid">{content}</div>
</main></body></html>"""


class DashboardHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, videos, demo, viewing_dir, **kwargs):
        self.videos, self.demo, self.viewing_dir = videos, demo, viewing_dir
        super().__init__(*args, **kwargs)

    def log_message(self, *_args):
        return

    def respond(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'self'; form-action 'self'; "
                         "media-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self.send_error(403)
            return
        request = urlsplit(self.path)
        if request.path == "/styles.css":
            self.respond((ROOT / "styles.css").read_bytes(), "text/css; charset=utf-8")
            return
        ids = {video.resource.sha256 for video in self.videos}
        if request.path == "/":
            query = parse_qs(request.query).get("q", [""])[0][:200]
            available = {identifier for identifier in ids if self.viewing_dir is not None
                         and (self.viewing_dir / f"{identifier}.mov").is_file()}
            self.respond(render(self.videos, query, self.demo, available).encode("utf-8"),
                         "text/html; charset=utf-8")
            return
        match = re.fullmatch(r"/viewing/([a-f0-9]{64})\.mov", request.path)
        if not match or self.viewing_dir is None or match[1] not in ids:
            self.send_error(404)
            return
        self.send_video(self.viewing_dir / f"{match[1]}.mov")

    def send_video(self, path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            self.send_error(404)
            return
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                self.send_error(404)
                return
            size = info.st_size
            start, end = 0, size - 1
            header = self.headers.get("Range")
            if header:
                bounds = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", header)
                if bounds and bounds[1]:
                    start = int(bounds[1])
                    end = min(int(bounds[2]), end) if bounds[2] else end
                elif bounds and bounds[2]:
                    start = max(size - int(bounds[2]), 0)
                else:
                    start = size
                if not 0 <= start <= end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
            self.send_response(206 if header else 200)
            self.send_header("Content-Type", "video/quicktime")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Accept-Ranges", "bytes")
            if header:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            remaining = end - start + 1
            self.send_header("Content-Length", str(remaining))
            self.end_headers()
            stream.seek(start)
            try:
                while remaining:
                    data = stream.read(min(remaining, 1024 * 1024))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)
            except (BrokenPipeError, ConnectionResetError):
                pass


def create_server(port, videos, *, demo=False, viewing_dir=None):
    handler = partial(DashboardHandler, videos=videos, demo=demo, viewing_dir=viewing_dir)
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--archive-dir", type=Path, help="Existing local archive directory")
    parser.add_argument("--viewing-dir", type=Path, help="Directory of local <original SHA-256>.mov copies")
    parser.add_argument("--s3-bucket")
    parser.add_argument("--s3-owner")
    parser.add_argument("--aws-profile")
    parser.add_argument("--allow-s3-read", action="store_true", help="Approve billable S3 inventory reads")
    args = parser.parse_args()
    cloud = any((args.s3_bucket, args.s3_owner, args.aws_profile, args.allow_s3_read))
    if cloud and not (args.s3_bucket and args.s3_owner and args.allow_s3_read):
        parser.error("S3 requires --s3-bucket, --s3-owner and --allow-s3-read")
    if args.demo and (args.archive_dir or cloud or args.viewing_dir):
        parser.error("--demo uses generated inventory only")
    if not (args.demo or args.archive_dir or cloud):
        parser.error("choose --demo, --archive-dir, or an approved S3 inventory")
    manifests = ()
    if args.archive_dir:
        fd = os.open(args.archive_dir, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        with ObjectStore(fd) as store:
            manifests = tuple(store.iter_manifests())
    records = ()
    if cloud:
        try:
            import boto3
        except ModuleNotFoundError:
            parser.error("S3 discovery requires the optional boto3 SDK")
        with boto3.Session(profile_name=args.aws_profile).client("s3") as client:
            archive = S3Archive(client, args.s3_bucket, args.s3_owner, approved=True)
            records = tuple(discover_recovery_records(archive))
    videos = demo_inventory() if args.demo else inventory(manifests, records)
    with create_server(args.port, videos, demo=args.demo, viewing_dir=args.viewing_dir) as server:
        print(f"Private dashboard: http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
