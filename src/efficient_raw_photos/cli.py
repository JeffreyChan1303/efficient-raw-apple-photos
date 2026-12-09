"""Plan, ingest, verify, and restore a manually selected media archive."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sqlite3
import tempfile
import subprocess
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .catalog import Catalog
from .config import Config
from .ingest import archive_ingest, plan_ingest
from .model import Manifest, Resource, SafetyError, removal_recommendations
from .recovery import restore_original
from .restore_journal import RestoreJournal
from .storage import ObjectStore
from .viewing_copy import create_viewing_copy
from .volume import ExternalVolume


def demo() -> dict:
    data = (b"Synthetic media fixture; contains no personal photographs.\n" * 8192)
    resource = Resource(hashlib.sha256(data).hexdigest(), len(data), "synthetic.bin", "original")
    manifest = Manifest("synthetic:example", (resource,), {"synthetic": True})
    with tempfile.TemporaryDirectory(prefix="erap-synthetic-") as directory:
        root = Path(directory)
        with ObjectStore.synthetic(root / "archive") as store:
            store.put_resource(resource, io.BytesIO(data))
            store.put_manifest(manifest)
            store.put_resource(resource, io.BytesIO(data))
            store.restore(resource, root / "restored.bin")
            assert (root / "restored.bin").read_bytes() == data
        with Catalog(root / "catalog.sqlite") as catalog:
            count = catalog.rebuild(root / "archive" / "manifests")
            assert len(catalog.search("synthetic:")) == 1
        return {"event": "synthetic_demo_passed", "bytes_verified": len(data),
                "manifests_recovered": count, "independent_backups": 0,
                "removal_recommendations": list(removal_recommendations())}


def _load_manifest(path: Path) -> Manifest:
    raw = path.read_bytes()
    if path.name != hashlib.sha256(raw).hexdigest() + ".json":
        raise SafetyError("Manifest content address mismatch")
    return Manifest.decode(raw)


def _scrub_manifests(store: ObjectStore, manifests: Iterable[Manifest], *,
                     archive_wide: bool) -> dict:
    objects = {}
    manifests_checked = 0
    for manifest in manifests:
        manifests_checked += 1
        manifest_id = manifest.identifier if archive_wide else None
        for index, resource in enumerate(manifest.resources):
            _, _, previous = objects.setdefault(resource.sha256, (manifest_id, index, resource))
            if previous.size != resource.size:
                raise SafetyError("Manifests list conflicting sizes for the same object")
    if not objects:
        raise SafetyError("The archive has no manifest objects to check")

    failures = []
    verified_bytes = 0
    for manifest_id, index, resource in objects.values():
        try:
            store.verify(resource)
        except (SafetyError, OSError) as exc:
            failure = {"resource_index": index, "error_type": type(exc).__name__}
            if manifest_id is not None:
                failure["manifest_id"] = manifest_id
            failures.append(failure)
        else:
            verified_bytes += resource.size
    result = {"event": "local_scrub_failed" if failures else "local_scrub_verified",
              "objects_checked": len(objects), "objects_verified": len(objects) - len(failures),
              "bytes_verified": verified_bytes, "failures": failures}
    if archive_wide:
        result["manifests_checked"] = manifests_checked
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", nargs="?",
        choices=("plan", "demo", "ingest-plan", "archive-local", "viewing-copy",
                 "restore-local", "scrub-local"),
        default="plan",
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--source-folder", type=Path, help="Flat folder of unmodified exports")
    parser.add_argument("--list-inputs", action="store_true",
                        help="Include private filenames in ingest-plan output")
    parser.add_argument("--source-video", type=Path, help="Original video for viewing-copy")
    parser.add_argument("--manifest", type=Path, help="HDD manifest for restore-local or scrub-local")
    parser.add_argument("--all", action="store_true", help="Check all archived manifests for scrub-local")
    parser.add_argument("--resource-index", type=int, help="Zero-based resource in the manifest")
    parser.add_argument("--destination", type=Path, help="New output file for restore-local or viewing-copy")
    parser.add_argument("--restore-journal", type=Path,
                        help="Optional private SQLite journal for restore-local")
    args = parser.parse_args(argv)
    if args.restore_journal is not None and args.command != "restore-local":
        parser.error("--restore-journal requires restore-local")
    if args.all and args.command != "scrub-local":
        parser.error("--all requires scrub-local")
    if args.source_folder is not None and args.command not in ("ingest-plan", "archive-local"):
        parser.error("--source-folder requires ingest-plan or archive-local")
    if args.list_inputs and args.command != "ingest-plan":
        parser.error("--list-inputs requires ingest-plan")
    if args.source_video is not None and args.command != "viewing-copy":
        parser.error("--source-video requires viewing-copy")
    try:
        config = Config.load(args.config) if args.config else Config()
        if args.command == "demo":
            result = demo()
        elif args.command in ("ingest-plan", "archive-local"):
            if args.source_folder is None:
                parser.error(f"{args.command} requires --source-folder")
            if args.command == "ingest-plan":
                ingest = plan_ingest(args.source_folder)
                event = "ingest_planned"
            else:
                if not config.mount_path or not config.volume_uuid:
                    parser.error("archive-local requires a configured external volume")
                volume = ExternalVolume(Path(config.mount_path), config.volume_uuid, config.archive_name)
                with ObjectStore.on_volume(volume) as store:
                    ingest = archive_ingest(args.source_folder, store)
                event = "local_archive_verified"
            result = {"event": event, "assets": len(ingest.manifests),
                      "manifest_ids": [manifest.identifier for manifest in ingest.manifests],
                      "skipped_entries": len(ingest.skipped_names)}
            if args.list_inputs:
                result["inputs"] = [
                    [resource.original_name for resource in manifest.resources]
                    for manifest in ingest.manifests
                ]
                result["skipped_names"] = list(ingest.skipped_names)
        elif args.command == "viewing-copy":
            if args.source_video is None or args.destination is None:
                parser.error("viewing-copy requires --source-video and --destination")
            copy = create_viewing_copy(args.source_video, args.destination)
            result = {"event": "viewing_copy_created", "original_bytes": copy.original_bytes,
                      "viewing_bytes": copy.viewing_bytes,
                      "capture_date_verified": copy.capture_date_verified,
                      "location_verified": copy.location_verified}
        elif args.command == "scrub-local":
            if not config.mount_path or not config.volume_uuid:
                parser.error("scrub-local requires a configured volume")
            if args.all == (args.manifest is not None):
                parser.error("scrub-local requires either --manifest or --all")
            if args.resource_index is not None or args.destination is not None:
                parser.error("scrub-local checks the whole manifest without a destination")
            volume = ExternalVolume(Path(config.mount_path), config.volume_uuid, config.archive_name)
            with ObjectStore.on_volume(volume) as store:
                manifests = store.iter_manifests() if args.all else (_load_manifest(args.manifest),)
                result = _scrub_manifests(store, manifests, archive_wide=args.all)
            print(json.dumps(result, sort_keys=True))
            return 1 if result["failures"] else 0
        elif args.command == "restore-local":
            if (args.manifest is None or args.resource_index is None or args.destination is None
                    or not config.mount_path or not config.volume_uuid):
                parser.error("restore-local requires configured volume, manifest, resource index and destination")
            manifest = _load_manifest(args.manifest)
            if not 0 <= args.resource_index < len(manifest.resources):
                raise SafetyError("Manifest resource index out of range")
            volume = ExternalVolume(Path(config.mount_path), config.volume_uuid, config.archive_name)
            resource = manifest.resources[args.resource_index]
            result = {"event": "local_restore_verified", "bytes_verified": resource.size}
            with ObjectStore.on_volume(volume) as store:
                if args.restore_journal is None:
                    store.restore(resource, args.destination)
                else:
                    result["status"] = restore_original(
                        resource, args.destination, store=store,
                        journal=RestoreJournal(args.restore_journal),
                    )
        else:
            result = {"event": "dry_run_plan", "dry_run": config.dry_run,
                      "photos_access": False, "aws_access": False,
                      "live_pipeline": "unavailable", "removal_recommendations": [],
                      "next_step": "Run demo for a synthetic archive/restore exercise"}
        print(json.dumps(result, sort_keys=True))
        return 0
    except (SafetyError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        # Paths/metadata/credentials from exceptions are not included in logs.
        print(json.dumps({"event": "operation_failed", "error_type": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
