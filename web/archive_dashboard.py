"""Private, read-only media archive browser."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import stat
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from typing import Callable, Iterable
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from efficient_raw_photos.ingest import VIDEO_EXTENSIONS
from efficient_raw_photos.model import Manifest, Resource, SafetyError
from efficient_raw_photos.recovery import RecoveryRecord, discover_recovery_records
from efficient_raw_photos.s3 import S3Archive, UploadReceipt
from efficient_raw_photos.storage import ObjectStore

ROOT = Path(__file__).resolve().parent
PHOTO_EXTENSIONS = frozenset({".dng", ".heic", ".heif", ".jpeg", ".jpg", ".png"})
PHOTO_UTI_EXTENSIONS = {
    "com.adobe.raw-image": ".dng",
    "public.heic": ".heic",
    "public.heif": ".heif",
    "public.jpeg": ".jpg",
    "public.png": ".png",
}


@dataclass(frozen=True)
class ArchiveItem:
    manifest_id: str
    resource_index: int
    resource: Resource
    local_manifest: bool
    uploads: tuple[UploadReceipt, ...]
    photo_extension: str | None = None

    @property
    def identifier(self) -> str:
        return f"{self.manifest_id}:{self.resource_index}"


def _photo_extension(manifest: Manifest, resource: Resource, extension: str) -> str | None:
    if resource.role != "original":
        return None
    if (manifest.metadata.get("source") == "apple-photos" and manifest.asset_id.startswith("apple-photos:")
            and manifest.metadata.get("kind") == "photo"):
        uti = manifest.metadata.get("uti")
        if isinstance(uti, str) and uti in PHOTO_UTI_EXTENSIONS:
            return PHOTO_UTI_EXTENSIONS[uti]
        if extension in PHOTO_EXTENSIONS:
            return extension
    if manifest.metadata.get("source") == "folder-export" and extension == ".dng":
        return extension
    return None


def inventory(manifests: Iterable[Manifest] = (),
              records: Iterable[RecoveryRecord] = ()) -> tuple[ArchiveItem, ...]:
    copies = {manifest.identifier: manifest for manifest in manifests}
    all_manifests = dict(copies)
    receipts = {}
    for record in records:
        identifier = record.manifest.identifier
        all_manifests[identifier] = record.manifest
        for upload in record.uploads:
            receipts.setdefault(identifier, {}).setdefault(upload.key, set()).add(upload)
    items = []
    for identifier, manifest in all_manifests.items():
        for index, resource in enumerate(manifest.resources):
            suffix = Path(resource.original_name).suffix.lower()
            photo_extension = _photo_extension(manifest, resource, suffix)
            if photo_extension or suffix in VIDEO_EXTENSIONS:
                uploads = receipts.get(identifier, {}).get(resource.key, ())
                items.append(ArchiveItem(identifier, index, resource, identifier in copies, tuple(sorted(
                    uploads, key=lambda entry: (entry.bucket, entry.version_id))), photo_extension))
    return tuple(sorted(items, key=lambda item: item.resource.original_name.casefold()))


def demo_inventory() -> tuple[ArchiveItem, ...]:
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


COLLECTIONS = (
    ("all", "All media"),
    ("videos", "Videos"),
    ("photos", "Photos"),
    ("local", "Local archive"),
    ("s3", "S3 receipts"),
    ("viewing", "Viewing copies"),
    ("without-viewing", "Without viewing copy"),
)
SORT_KEYS = {
    "name": lambda item: item.resource.original_name.casefold(),
    "size": lambda item: item.resource.size,
    "backup": lambda item: not bool(item.uploads),
}


def _size(size: int) -> str:
    if size >= 1_000_000_000:
        return f"{size / 1e9:,.2f} GB"
    if size >= 1_000_000:
        return f"{size / 1e6:,.1f} MB"
    if size >= 1_000:
        return f"{size / 1e3:,.1f} KB"
    return f"{size:,} bytes"


def _viewing_size(path: Path) -> int | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISREG(info.st_mode) and info.st_size > 0:
        return info.st_size
    return None


def _local_original_status(archive_dir: Path, resource: Resource) -> tuple[str, bool]:
    try:
        with ObjectStore.in_staging_directory(archive_dir) as store, store.open_resource(resource) as source:
            if os.fstat(source.fileno()).st_size != resource.size:
                return "Local file size differs from the manifest", False
    except FileNotFoundError:
        return "Manifest found, local file missing", False
    except (OSError, SafetyError):
        return "Manifest found, local file unreadable", False
    return "Local file found, checksum checked at download", True


def _details(item: ArchiveItem, viewing_size: int | None, original_status: str, can_restore: bool) -> str:
    resource = item.resource
    name = escape(resource.original_name)
    preview = '<p class="inspector-empty">No local viewing copy. Viewing copies are optional.</p>'
    if item.photo_extension:
        preview = '<p class="inspector-empty">Archived photo original</p>'
        viewing_size = None
    elif viewing_size is not None:
        preview = (
            f'<video controls preload="none" aria-label="Viewing copy of {name}" '
            f'src="/viewing/{resource.sha256}.mov"></video>'
            f'<div class="viewing-handoff"><a href="/download/{item.identifier}">Download viewing copy</a>'
            '<details><summary>Check the copy on your iPhone</summary>'
            '<ol><li>AirDrop the viewing copy and open it in Photos.</li>'
            '<li>Play it and check the sound, orientation, capture date, and location where available.</li>'
            '<li>Keep the original in Photos throughout the pilot.</li></ol></details></div>'
        )
    viewing_details = ""
    if viewing_size is not None:
        viewing_details = f"<dt>Viewing copy size</dt><dd>{_size(viewing_size)}</dd>"
        difference = resource.size - viewing_size
        if difference > 0:
            viewing_details += f"<dt>Potential space savings</dt><dd>{_size(difference)}</dd>"
    receipts = "".join(
        f"<li>{escape(upload.bucket)}<br><code>{escape(upload.version_id)}</code></li>"
        for upload in item.uploads
    )
    storage = (
        f"<ul>{receipts}</ul><p>Receipts record uploads. A cloud restore checks whether the file can be recovered.</p>"
        if receipts else "<p>No S3 receipt found.</p>"
    )
    recovery = (
        f'<form class="viewing-handoff" method="post" action="/restore/{item.identifier}">'
        '<button type="submit">Download verified original</button>'
        f' <button type="submit" formaction="/verify/{item.identifier}">Check checksum</button>'
        '<p>Both actions check the full local file. A checksum check needs no extra copy.</p></form>'
        if can_restore else ""
    )
    return f"""<h2>{name}</h2>
    {preview}<dl>
      <dt>Original size</dt><dd>{_size(resource.size)}</dd>
      {viewing_details}
      <dt>Local original</dt><dd>{original_status}</dd>
      <dt>Original SHA-256</dt><dd><code>{resource.sha256}</code></dd>
      <dt>Manifest</dt><dd><code>{item.manifest_id}</code></dd>
      <dt>Resource index</dt><dd>{item.resource_index}</dd>
    </dl>{recovery}
    <h3>Recorded S3 versions</h3>{storage}"""


def render(items: tuple[ArchiveItem, ...], query: str, demo: bool, viewing_sizes: dict[str, int], *,
           collection: str = "all", sort: str = "name", descending: bool = False,
           selected_id: str = "", inspect_original: Callable[[Resource], tuple[str, bool]] | None = None) -> str:
    filters = {
        "all": lambda _: True,
        "videos": lambda item: not item.photo_extension,
        "photos": lambda item: bool(item.photo_extension),
        "local": lambda item: item.local_manifest,
        "s3": lambda item: bool(item.uploads),
        "viewing": lambda item: not item.photo_extension and item.resource.sha256 in viewing_sizes,
        "without-viewing": lambda item: not item.photo_extension and item.local_manifest
        and item.resource.sha256 not in viewing_sizes,
    }
    collection = collection if collection in filters else "all"
    sort = sort if sort in SORT_KEYS else "name"
    direction = "desc" if descending else "asc"
    visible = sorted(
        (item for item in items if filters[collection](item)
         and query.casefold() in item.resource.original_name.casefold()),
        key=SORT_KEYS[sort], reverse=descending,
    )
    selected = next((item for item in visible if item.identifier == selected_id),
                    visible[0] if visible else None)

    def link(**updates):
        values = {"collection": collection, "q": query, "sort": sort, "direction": direction,
                  "selected": selected.identifier if selected else ""}
        values.update(updates)
        return "/?" + escape(urlencode({key: value for key, value in values.items() if value}))

    navigation = []
    for key, label in COLLECTIONS:
        current = ' aria-current="page"' if key == collection else ''
        count = sum(filters[key](item) for item in items)
        navigation.append(f'<a href="{link(collection=key, selected="")}"{current}>'
                          f'{label}<span>{count}</span></a>')
    headings = []
    for key, label in (("name", "Name"), ("size", "Size"), ("backup", "S3 backup")):
        order = f' aria-sort="{"descending" if descending else "ascending"}"' if sort == key else ''
        target_direction = "desc" if sort == key and not descending else "asc"
        headings.append(f'<th scope="col"{order}><a href="{link(sort=key, direction=target_direction)}">'
                        f'{label}</a></th>')
    rows = []
    for item in visible:
        resource = item.resource
        current = ' aria-current="true"' if item == selected else ''
        recorded = "Recorded" if item.uploads else "No receipt"
        icon = "▧" if item.photo_extension else "▷"
        rows.append(
            f'<tr><td><a class="file-link" href="{link(selected=item.identifier)}"{current}>'
            f'<span class="file-icon" aria-hidden="true">{icon}</span>{escape(resource.original_name)}</a>'
            f'</td><td>{_size(resource.size)}</td><td>{recorded}</td></tr>'
        )
    photo_count = sum(filters["photos"](item) for item in items)
    if collection == "photos":
        item_label, total = "photos", photo_count
    elif collection in ("videos", "viewing", "without-viewing") or not photo_count:
        item_label, total = "videos", len(items) - photo_count
    else:
        item_label, total = "items", len(items)
    body = "".join(rows) or f'<tr><td colspan="3">No {item_label} match your search.</td></tr>'
    label = "Sample inventory" if demo else "Private archive"
    details = "<p>Select an item to see its details.</p>"
    if selected:
        status, can_restore = "No local manifest found", False
        if selected.local_manifest:
            status = "Manifest recorded"
            if inspect_original is not None:
                status, can_restore = inspect_original(selected.resource)
        details = _details(selected, viewing_sizes.get(selected.resource.sha256), status, can_restore)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Media archive | Photos Archive</title><link rel="stylesheet" href="/styles.css"></head>
<body><header class="masthead"><div class="shell masthead-inner">
<a href="/" class="wordmark"><span class="brand-mark" aria-hidden="true"></span>Photos Archive</a>
<span class="nav-link">{label}</span></div></header>
<main class="shell library">
<div class="library-toolbar">
<h1>Media archive</h1>
<form class="archive-search" action="/" method="get">
<input type="hidden" name="collection" value="{collection}">
<input type="hidden" name="sort" value="{sort}">
<input type="hidden" name="direction" value="{direction}">
<div class="signup-fields"><input id="query" name="q" value="{escape(query)}"
  aria-label="Search archive" placeholder="Search archive" type="search">
<button type="submit">Search</button></div>
</form>
</div>
<div class="archive-window">
<nav class="archive-sidebar" aria-label="Archive collections">{"".join(navigation)}</nav>
<section class="archive-list" aria-label="Archived items">
<div class="video-info">{len(rows)} of {total} {item_label}</div>
<div class="archive-table-wrap"><table class="archive-table">
<thead><tr>{"".join(headings)}</tr></thead><tbody>{body}</tbody>
</table></div></section>
<aside class="archive-inspector" aria-label="Selected item details">{details}</aside>
</div>
</main></body></html>"""


class DashboardHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, load_inventory, demo, viewing_dir, archive_dir, restore_lock, **kwargs):
        self.load_inventory, self.demo, self.viewing_dir = load_inventory, demo, viewing_dir
        self.archive_dir, self.restore_lock = archive_dir, restore_lock
        super().__init__(*args, **kwargs)

    def log_message(self, *_args):
        return

    def respond(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'self'; form-action 'self'; "
                         "media-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def original_result(self, status: int, title: str, guidance: str, identifier: str | None = None):
        link = "/?" + urlencode({"selected": identifier}) if identifier else "/"
        label = "Return to selected item" if identifier else "Return to archive"
        page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} | Photos Archive</title><link rel="stylesheet" href="/styles.css"></head>
<body><main class="shell library">
<h1>{escape(title)}</h1><p>{escape(guidance)}</p>
<p><a href="{escape(link)}">{label}</a></p>
</main></body></html>"""
        self.respond(page.encode("utf-8"), "text/html; charset=utf-8", status)

    def do_GET(self):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self.send_error(403)
            return
        request = urlsplit(self.path)
        if request.path == "/styles.css":
            self.respond((ROOT / "styles.css").read_bytes(), "text/css; charset=utf-8")
            return
        try:
            items = self.load_inventory()
        except (OSError, SafetyError):
            self.send_error(503, "Unable to read the local archive")
            return
        videos = tuple(item for item in items if not item.photo_extension)
        ids = {video.resource.sha256 for video in videos}
        if request.path == "/":
            params = parse_qs(request.query)
            query = params.get("q", [""])[0][:200]
            viewing_sizes = {}
            if self.viewing_dir is not None:
                for identifier in ids:
                    size = _viewing_size(self.viewing_dir / f"{identifier}.mov")
                    if size is not None:
                        viewing_sizes[identifier] = size
            page = render(
                items, query, self.demo, viewing_sizes,
                collection=params.get("collection", ["all"])[0],
                sort=params.get("sort", ["name"])[0],
                descending=params.get("direction", ["asc"])[0] == "desc",
                selected_id=params.get("selected", [""])[0],
                inspect_original=partial(_local_original_status, self.archive_dir)
                if self.archive_dir is not None and not self.demo else None,
            )
            self.respond(page.encode("utf-8"),
                         "text/html; charset=utf-8")
            return
        download = re.fullmatch(r"/download/([a-f0-9]{64}:[0-9]+)", request.path)
        if download and self.viewing_dir is not None:
            video = next((item for item in videos if item.identifier == download[1]), None)
            if video is not None:
                name = Path(video.resource.original_name).stem + "-viewing.mov"
                self.send_video(self.viewing_dir / f"{video.resource.sha256}.mov", filename=name)
                return
        match = re.fullmatch(r"/viewing/([a-f0-9]{64})\.mov", request.path)
        if not match or self.viewing_dir is None or match[1] not in ids:
            self.send_error(404)
            return
        self.send_video(self.viewing_dir / f"{match[1]}.mov")

    def do_POST(self):
        host = f"127.0.0.1:{self.server.server_port}"
        if self.headers.get("Host") != host or self.headers.get("Origin") != f"http://{host}":
            self.send_error(403)
            return
        match = re.fullmatch(r"/(restore|verify)/([a-f0-9]{64}:[0-9]+)", self.path)
        if not match or self.archive_dir is None or self.demo:
            self.send_error(404)
            return
        action, identifier = match.groups()
        if not self.restore_lock.acquire(blocking=False):
            self.original_result(503, "A local archive operation is already running",
                                 "Wait for the current check or download to finish, then try again.", identifier)
            return
        try:
            self.check_local_original(identifier, download=action == "restore")
        finally:
            self.restore_lock.release()

    def check_local_original(self, identifier: str, *, download: bool):
        with ExitStack() as cleanup:
            try:
                with ObjectStore.in_staging_directory(self.archive_dir) as store:
                    items = inventory(store.iter_manifests())
                    original = next((item for item in items if item.identifier == identifier), None)
                    if original is None:
                        self.original_result(404, "Archive record unavailable",
                                             "Check that the archive drive is connected and reopen the item.")
                        return
                    if not download:
                        store.verify(original.resource)
                        self.original_result(200, "Local original verified",
                                             f"{original.resource.original_name} matches the archive manifest. "
                                             f"Checked {_size(original.resource.size)} against its SHA-256 checksum.",
                                             identifier)
                        return
                    directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="photos-archive-restore-"))
                    destination = Path(directory) / "original"
                    store.restore(original.resource, destination)
                stream = destination.open("rb")
            except FileNotFoundError:
                self.original_result(404, "Local original unavailable",
                                     "Reconnect the archive drive or recover from another backup.", identifier)
                return
            except SafetyError:
                self.original_result(409, "The local original did not pass verification",
                                     "If you have another backup, recover the original from that copy.", identifier)
                return
            except OSError:
                guidance = "Check that the archive drive is connected."
                if download:
                    guidance += " Check that the Mac has enough free space for the download."
                self.original_result(503, "Unable to read the local original", guidance, identifier)
                return
            with stream:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(original.resource.size))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                name = original.resource.original_name
                suffix = Path(name).suffix.lower()
                fallback = "original" + (original.photo_extension or suffix)
                if not suffix and original.photo_extension:
                    name += original.photo_extension
                self.send_header("Content-Disposition",
                                 f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}")
                self.end_headers()
                try:
                    shutil.copyfileobj(stream, self.wfile, length=1024 * 1024)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    def send_video(self, path: Path, *, filename: str | None = None):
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
            if filename is not None:
                self.send_header(
                    "Content-Disposition",
                    f"attachment; filename=\"viewing-copy.mov\"; filename*=UTF-8''{quote(filename, safe='')}",
                )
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


def create_server(port, items=(), *, demo=False, viewing_dir=None, archive_dir=None, records=()):
    initial_inventory = inventory(records=records) if records else items

    def load_inventory():
        if archive_dir is None:
            return initial_inventory
        with ObjectStore.in_staging_directory(archive_dir) as store:
            return inventory(store.iter_manifests(), records)

    handler = partial(DashboardHandler, load_inventory=load_inventory, demo=demo, viewing_dir=viewing_dir,
                      archive_dir=archive_dir, restore_lock=Lock())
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
    if args.archive_dir:
        with ObjectStore.in_staging_directory(args.archive_dir):
            pass
    records = ()
    if cloud:
        try:
            import boto3
        except ModuleNotFoundError:
            parser.error("S3 discovery requires the optional boto3 SDK")
        with boto3.Session(profile_name=args.aws_profile).client("s3") as client:
            archive = S3Archive(client, args.s3_bucket, args.s3_owner, approved=True)
            records = tuple(discover_recovery_records(archive))
    items = demo_inventory() if args.demo else ()
    with create_server(args.port, items, demo=args.demo, viewing_dir=args.viewing_dir,
                       archive_dir=args.archive_dir, records=records) as server:
        print(f"Private dashboard: http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
