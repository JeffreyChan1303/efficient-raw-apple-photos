"""Plan, ingest, verify, and restore a manually selected media archive."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .catalog import Catalog
from .config import Config
from .ingest import VIDEO_EXTENSIONS, archive_ingest, archive_photos_export, archive_video, plan_ingest
from .model import Manifest, Resource, SafetyError, removal_recommendations
from .recovery import RecoveryRecord, replicate, restore_original
from .restore_journal import RestoreJournal
from .s3 import S3Archive
from .storage import ObjectStore
from .upload_journal import UploadJournal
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


def _open_local_store(config: Config, staging: Optional[Path]) -> ObjectStore:
    if staging is not None:
        return ObjectStore.in_staging_directory(staging)
    volume = ExternalVolume(Path(config.mount_path), config.volume_uuid, config.archive_name)
    return ObjectStore.on_volume(volume)


@contextmanager
def _open_cloud_archive(bucket: str, owner: str, profile: Optional[str]):
    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError as exc:
        raise SafetyError("Install the optional AWS SDK for cloud operations") from exc
    try:
        with boto3.Session(profile_name=profile).client("s3") as client:
            yield S3Archive(client, bucket, owner, approved=True)
    except (BotoCoreError, ClientError) as exc:
        raise SafetyError("AWS archive operation failed") from exc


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
        choices=("plan", "demo", "ingest-plan", "archive-local", "archive-photos-export", "archive-video", "viewing-copy",
                 "restore-local", "scrub-local", "replicate-cloud", "restore-cloud"),
        default="plan",
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--staging-dir", type=Path, help="Existing temporary archive directory")
    parser.add_argument("--source-folder", type=Path, help="Folder of unmodified exports or single Photos export")
    parser.add_argument("--list-inputs", action="store_true",
                        help="Include private filenames in ingest-plan output")
    parser.add_argument("--source-video", type=Path, help="Original video for archive-video or viewing-copy")
    parser.add_argument("--apple-log-lut", type=Path, help="Apple Log to Rec. 709 .cube for conversion")
    video_output = parser.add_mutually_exclusive_group()
    video_output.add_argument("--viewing-dir", type=Path, help="Write a manifest-linked copy for the dashboard")
    video_output.add_argument("--archive-only", action="store_true",
                              help="With archive-video, archive and verify the original without transcoding")
    manifest_ref = parser.add_mutually_exclusive_group()
    manifest_ref.add_argument("--manifest", type=Path, help="Path to a content-addressed archive manifest")
    manifest_ref.add_argument("--manifest-id", help="With restore-local, read the manifest by its full ID from the selected archive")
    parser.add_argument("--all", action="store_true", help="Check all archived manifests for scrub-local")
    parser.add_argument("--resource-index", type=int, help="Zero-based resource in the manifest")
    parser.add_argument("--destination", type=Path, help="New output file for a restore or viewing copy")
    parser.add_argument("--restore-journal", type=Path,
                        help="Optional private SQLite journal for restore")
    parser.add_argument("--upload-journal", type=Path, help="Private SQLite journal for replication")
    parser.add_argument("--s3-bucket")
    parser.add_argument("--s3-owner")
    parser.add_argument("--aws-profile")
    parser.add_argument("--approve-aws", action="store_true", help="Approve potentially billable requests")
    parser.add_argument("--recovery-id", help="SHA-256 of the replicated recovery record")
    parser.add_argument("--recovery-version", help="S3 version ID of the recovery record")
    args = parser.parse_args(argv)
    cloud = args.command in ("replicate-cloud", "restore-cloud")
    if cloud and not (args.s3_bucket and args.s3_owner and args.approve_aws):
        parser.error("cloud operations require --s3-bucket, --s3-owner and --approve-aws")
    if not cloud and any((args.s3_bucket, args.s3_owner, args.aws_profile, args.approve_aws)):
        parser.error("S3 options require replicate-cloud or restore-cloud")
    if args.manifest_id is not None and args.command != "restore-local":
        parser.error("--manifest-id requires restore-local")
    if args.restore_journal is not None and args.command not in ("restore-local", "restore-cloud"):
        parser.error("--restore-journal requires a restore command")
    if args.upload_journal is not None and args.command != "replicate-cloud":
        parser.error("--upload-journal requires replicate-cloud")
    if (args.recovery_id is not None or args.recovery_version is not None) and args.command != "restore-cloud":
        parser.error("recovery record options require restore-cloud")
    if args.all and args.command != "scrub-local":
        parser.error("--all requires scrub-local")
    if args.source_folder is not None and args.command not in ("ingest-plan", "archive-local", "archive-photos-export"):
        parser.error("--source-folder requires ingest-plan, archive-local or archive-photos-export")
    if args.list_inputs and args.command != "ingest-plan":
        parser.error("--list-inputs requires ingest-plan")
    if args.archive_only and args.command != "archive-video":
        parser.error("--archive-only requires archive-video")
    if args.archive_only and args.apple_log_lut is not None:
        parser.error("--apple-log-lut requires conversion and cannot be used with --archive-only")
    if args.command not in ("archive-video", "viewing-copy") and any(
        option is not None for option in (args.source_video, args.viewing_dir, args.apple_log_lut)
    ):
        parser.error("video options require archive-video or viewing-copy")
    if args.staging_dir is not None and args.command not in (
        "archive-local", "archive-photos-export", "archive-video", "viewing-copy", "restore-local", "scrub-local", "replicate-cloud",
    ):
        parser.error("--staging-dir requires a local archive command or replicate-cloud")
    try:
        config = Config.load(args.config) if args.config else Config()
        if args.staging_dir is not None and (config.mount_path or config.volume_uuid):
            parser.error("choose either an external volume or --staging-dir")
        if args.command == "demo":
            result = demo()
        elif args.command in ("ingest-plan", "archive-local"):
            if args.source_folder is None:
                parser.error(f"{args.command} requires --source-folder")
            if args.command == "ingest-plan":
                ingest = plan_ingest(args.source_folder)
                event = "ingest_planned"
            else:
                if args.staging_dir is None and not (config.mount_path and config.volume_uuid):
                    parser.error("archive-local requires an external volume or --staging-dir")
                with _open_local_store(config, args.staging_dir) as store:
                    ingest = archive_ingest(args.source_folder, store)
                event = ("staged_archive_verified" if args.staging_dir is not None
                         else "local_archive_verified")
            result = {"event": event, "assets": len(ingest.manifests),
                      "manifest_ids": [manifest.identifier for manifest in ingest.manifests],
                      "skipped_entries": len(ingest.skipped_names)}
            if args.list_inputs:
                result["inputs"] = [
                    [resource.original_name for resource in manifest.resources]
                    for manifest in ingest.manifests
                ]
                result["skipped_names"] = list(ingest.skipped_names)
            if args.staging_dir is not None:
                result["independent_backups"] = 0
        elif args.command == "archive-photos-export":
            if args.source_folder is None:
                parser.error("archive-photos-export requires --source-folder")
            if args.staging_dir is None and not (config.mount_path and config.volume_uuid):
                parser.error("archive-photos-export requires an external volume or --staging-dir")
            with _open_local_store(config, args.staging_dir) as store:
                manifest = archive_photos_export(args.source_folder, store)
            result = {"event": "photos_export_archived", "manifest_id": manifest.identifier,
                      "resource_index": 0, "original_bytes": manifest.resources[0].size,
                      "archive_target": "staging" if args.staging_dir is not None else "external_volume"}
            if args.staging_dir is not None:
                result["independent_backups"] = 0
        elif args.command == "archive-video":
            if args.source_video is None or (not args.archive_only and args.viewing_dir is None):
                parser.error("archive-video requires --source-video and either --viewing-dir or --archive-only")
            if args.staging_dir is None and not (config.mount_path and config.volume_uuid):
                parser.error("archive-video requires an external volume or --staging-dir")
            if any(option is not None for option in (args.manifest, args.resource_index, args.destination)):
                parser.error("archive-video generates its own manifest and output paths")
            if args.viewing_dir is not None and (not args.viewing_dir.is_dir() or args.viewing_dir.is_symlink()):
                raise SafetyError("Choose an existing directory for viewing copies")
            with _open_local_store(config, args.staging_dir) as store:
                manifest = archive_video(args.source_video, store)
            original = manifest.resources[0]
            result = {"event": "video_archived", "manifest_id": manifest.identifier,
                      "resource_index": 0, "resources_verified": len(manifest.resources),
                      "original_bytes": original.size,
                      "archive_target": "staging" if args.staging_dir is not None else "external_volume"}
            if args.staging_dir is not None:
                result["independent_backups"] = 0
            if args.archive_only:
                result["viewing_status"] = "skipped"
            else:
                viewing_name = f"{original.sha256}.mov"
                try:
                    copy = create_viewing_copy(args.source_video, args.viewing_dir / viewing_name,
                                               expected_sha256=original.sha256,
                                               apple_log_lut=args.apple_log_lut)
                except (SafetyError, OSError, subprocess.SubprocessError) as exc:
                    result["event"] = "original_archived_viewing_copy_failed"
                    result["viewing_status"] = "failed"
                    result["error_type"] = type(exc).__name__
                    if isinstance(exc, SafetyError):
                        result["viewing_error"] = str(exc)
                    print(json.dumps(result, sort_keys=True))
                    return 1
                result.update(viewing_status="created", viewing_file=viewing_name,
                              viewing_bytes=copy.viewing_bytes,
                              capture_date_verified=copy.capture_date_verified,
                              location_verified=copy.location_verified)
        elif args.command == "viewing-copy":
            if (args.destination is None) == (args.viewing_dir is None):
                parser.error("viewing-copy requires either --destination or --viewing-dir")
            from_archive = args.source_video is None
            if from_archive and args.staging_dir is None and not (config.mount_path and config.volume_uuid):
                parser.error("viewing-copy requires --source-video, a configured volume, or --staging-dir")
            if not from_archive and args.staging_dir is not None:
                parser.error("choose either --source-video or --staging-dir")
            options = {"apple_log_lut": args.apple_log_lut} if args.apple_log_lut else {}
            if args.viewing_dir is None and not from_archive:
                copy = create_viewing_copy(args.source_video, args.destination, **options)
            else:
                if args.manifest is None or args.resource_index is None:
                    parser.error("archive-based or dashboard viewing copies require --manifest and --resource-index")
                manifest = _load_manifest(args.manifest)
                if not 0 <= args.resource_index < len(manifest.resources):
                    raise SafetyError("Manifest resource index out of range")
                item = manifest.resources[args.resource_index]
                if Path(item.original_name).suffix.lower() not in VIDEO_EXTENSIONS:
                    raise SafetyError("Selected manifest resource is not a video")
                destination = (args.viewing_dir / f"{item.sha256}.mov"
                               if args.viewing_dir is not None else args.destination)
                if from_archive:
                    if destination.suffix.lower() != ".mov":
                        raise SafetyError("Choose a new .mov path for the viewing copy")
                    if os.path.lexists(destination):
                        raise FileExistsError(destination)
                    if destination.parent.is_symlink():
                        raise SafetyError("Choose a regular output directory")
                    with tempfile.TemporaryDirectory(prefix=".viewing-source-", dir=destination.parent) as workspace:
                        original = Path(workspace) / Path(item.original_name).name
                        with _open_local_store(config, args.staging_dir) as store:
                            store.restore(item, original)
                        copy = create_viewing_copy(original, destination, expected_sha256=item.sha256, **options)
                else:
                    copy = create_viewing_copy(args.source_video, destination,
                                               expected_sha256=item.sha256, **options)
            result = {"event": "viewing_copy_created", "original_bytes": copy.original_bytes,
                      "viewing_bytes": copy.viewing_bytes,
                      "capture_date_verified": copy.capture_date_verified,
                      "location_verified": copy.location_verified}
        elif args.command == "scrub-local":
            if args.staging_dir is None and not (config.mount_path and config.volume_uuid):
                parser.error("scrub-local requires a configured volume or --staging-dir")
            if args.all == (args.manifest is not None):
                parser.error("scrub-local requires either --manifest or --all")
            if args.resource_index is not None or args.destination is not None:
                parser.error("scrub-local checks the whole manifest without a destination")
            with _open_local_store(config, args.staging_dir) as store:
                manifests = store.iter_manifests() if args.all else (_load_manifest(args.manifest),)
                result = _scrub_manifests(store, manifests, archive_wide=args.all)
            print(json.dumps(result, sort_keys=True))
            return 1 if result["failures"] else 0
        elif args.command == "replicate-cloud":
            if args.manifest is None or args.upload_journal is None:
                parser.error("replicate-cloud requires --manifest and --upload-journal")
            if args.staging_dir is None and not (config.mount_path and config.volume_uuid):
                parser.error("replicate-cloud requires a configured volume or --staging-dir")
            manifest = _load_manifest(args.manifest)
            with _open_local_store(config, args.staging_dir) as store:
                with _open_cloud_archive(args.s3_bucket, args.s3_owner, args.aws_profile) as archive:
                    record, receipt = replicate(store, archive, manifest,
                                                journal=UploadJournal(args.upload_journal))
            result = {"event": "cloud_upload_verified", "recovery_id": record.identifier,
                      "recovery_version": receipt.version_id}
        elif args.command == "restore-cloud":
            if (not args.recovery_id or not args.recovery_version or args.destination is None
                    or args.resource_index is None):
                parser.error("restore-cloud requires a recovery ID, version, resource index and destination")
            if args.recovery_version == "null" or args.resource_index < 0:
                raise SafetyError("Cloud restore requires an immutable version and nonnegative index")
            journal = RestoreJournal(args.restore_journal) if args.restore_journal else None
            if journal is None and (args.destination.exists() or args.destination.is_symlink()):
                raise FileExistsError(args.destination)
            with _open_cloud_archive(args.s3_bucket, args.s3_owner, args.aws_profile) as archive:
                data = archive.read_recovery_record(args.recovery_id, args.recovery_version)
                record = RecoveryRecord.decode(data, args.recovery_id)
                if args.resource_index >= len(record.manifest.resources):
                    raise SafetyError("Manifest resource index out of range")
                resource = record.manifest.resources[args.resource_index]
                status = restore_original(resource, args.destination, archive=archive,
                                          record=record, journal=journal)
            result = {"event": status}
            if status in ("restored-from-s3", "verified-existing"):
                result["bytes_verified"] = resource.size
        elif args.command == "restore-local":
            if ((args.manifest is None and args.manifest_id is None) or args.resource_index is None
                    or args.destination is None):
                parser.error("restore-local requires --manifest or --manifest-id, resource index and destination")
            if args.staging_dir is None and not (config.mount_path and config.volume_uuid):
                parser.error("restore-local requires a configured volume or --staging-dir")
            manifest = _load_manifest(args.manifest) if args.manifest is not None else None
            with _open_local_store(config, args.staging_dir) as store:
                if manifest is None:
                    manifest = store.read_manifest(args.manifest_id)
                if not 0 <= args.resource_index < len(manifest.resources):
                    raise SafetyError("Manifest resource index out of range")
                resource = manifest.resources[args.resource_index]
                result = {"event": "local_restore_verified", "bytes_verified": resource.size}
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
