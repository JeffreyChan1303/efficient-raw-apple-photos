# Disaster recovery

Status: local manifest-based recovery exercised with synthetic bytes. S3 restore
API behavior was exercised with a fake S3 client. This is a runbook for the intended archive layout, not a
claim that any personal media has been backed up.

## If anything is uncertain

Keep the original Photos asset. Stop imports and recommendations. Preserve error
records and all manifests. Do not format a drive, overwrite a mismatching file,
remove S3 versions or empty Recently Deleted to repair an error.

## Recover without SQLite or the application

The archive uses:

- `objects/<64-character SHA-256>`: untouched bytes, no proprietary container.
- `manifests/<manifest-SHA-256>.json`: UTF-8 JSON with schema version, source asset
  ID, resource names, roles, byte counts, checksums and supplied metadata.

1. Locate a manifest using its source asset ID or metadata. Future manifests will
   also contain the replacement Photos ID. That mapping is not implemented yet.
2. Run `shasum -a 256` on the manifest. It should match its filename. Compare with
   an independently retained copy if tampering is possible.
3. For every resource, find `objects/<sha256>`, verify the SHA-256 and byte count.
4. Copy to a new recovery folder, preserving the original filename. If filenames
   collide across roles/assets, use separate asset/role directories. Do not
   overwrite another recovered file. Verify the copy again.
5. Recover every paired resource and metadata sidecar before declaring the asset
   restored. Open media with an appropriate decoder to check usability as well.
6. Restore to Photos only after review; the foundation has no import capability.

Useful built-in macOS commands (substitute your own verified paths):

```sh
shasum -a 256 /path/to/archive/objects/HASH
stat -f '%z' /path/to/archive/objects/HASH
```

A checksum match proves bytes agree with the recorded inventory. It cannot prove
that an incomplete export was a complete Photos asset in the first place.

A new SQLite index can be rebuilt using `Catalog.rebuild(manifest_directory)`.
Reconstruction validates each manifest filename against its bytes. It does not
silently mark backups verified or certify the referenced objects exist. If one
manifest is corrupt, stop and recover it from an independent copy; previously
indexed valid manifests remain searchable.

## HDD unavailable or corrupted

The recovery API can try the HDD first and fall back to an explicitly approved
S3 client when the HDD object fails verification or the drive is unavailable.
The local CLI reports HDD errors and leaves cloud retrieval to the API.
Preserve the corrupted object for investigation.

The archival API stores the same standalone JSON recovery record on HDD and in
S3 Standard under `recovery/<record-sha256>.json`. It contains the original
inventory, expected bucket owner, and exact version ID of each archived object.
Retrieve the record with `S3Archive.read_recovery_record`, validate it using
`RecoveryRecord.decode`, then call `restore_original` for a selected resource.
The API returns pending status until Glacier makes bytes available. It publishes
a new local file after verifying full SHA-256 and length. No SQLite database is
required.

If the record IDs are lost, create an `S3Archive` with the known bucket and
expected account ID after approving AWS request costs. Cloud discovery requires
permission to list object versions and read the versioned recovery records.
Use `discover_recovery_records(archive)` to find records, including versions
hidden by delete markers. To make manifests searchable by asset ID,
call `rebuild_cloud_catalog(archive, catalog)` with a local `Catalog`. It
returns the number of new manifests indexed and rolls back the scan if a record
fails verification or the scan is interrupted by an error. Discovery retrieves
only recovery records in S3 Standard. Use `restore_original` separately to
request and verify original bytes. Cloud discovery is available through the
Python API and has been tested with a fake client.

Pass a `RestoreJournal` to `restore_original` to persist each request, status
observation, error type, and verified publication. Keep the database in an
existing private local directory. `journal.events(resource, destination)`
returns the history for that resource and output path with UTC timestamps and
the exact S3 version for cloud events. The HDD-only CLI supports the same
journal with `--restore-journal`.

Retry with the same journal and destination. For cloud retrieval, a retry
checks S3 for the current status. If a previous attempt reached publication
and the file exists, the retry checks length and SHA-256 again without
overwriting it. The `verified-existing` status records a successful byte
check at the destination. Only a completed transfer records
`restored-from-hdd` or `restored-from-s3`.

## Glacier recovery and costs

After explicit cost approval:

1. Read bucket, key, version ID, full SHA-256 and length from recovery records.
2. Request a restore for that exact version. Deep Archive supports Standard and
   Bulk; the prototype selects Bulk and a seven-day temporary availability window.
3. Poll HEAD for completion. The adapter checks the temporary copy's UTC
   expiration before allowing a download. If S3 returns an invalid restore
   status, the adapter stops before issuing another retrieval request.
4. Download while the temporary copy is available, verify all bytes, and keep a
   separate durable local copy. An expired availability window requires another
   restore request. The archived object remains in Deep Archive.
5. Record a restoration-test receipt distinct from upload verification. Verify
   all resources, not just a representative thumbnail.

AWS documents typical Deep Archive availability within 12 hours for Standard and
48 hours for Bulk; these are not application deadlines or guarantees. Restores
can incur request fees, per-GB retrieval fees, temporary S3 Standard storage and
network egress. Deep Archive has a 180-day minimum storage duration. Exact costs
vary by region and volume; review current pricing before each large recovery.

At the advertised starting storage rate of $0.00099/GB-month, 1,000 GB is roughly
$0.99/month and 2,000 GB roughly $1.98/month for payload storage alone. This is
not a $1–2 total bill guarantee. Object overhead, uploads, manifest storage,
versions, retrieval and egress add cost; ProRes growth can exceed the budget.

## Recovery drills required before real recommendations

Use an explicitly selected, disposable Photos test library. Archive all resource
types, remove access to the local staging area, restore from HDD, then simulate
HDD loss and restore from S3. Rebuild the index from independently held manifests.
Compare every resource checksum, metadata and visual output. Test missing
credentials, expired restoration windows, partial resource sets and corrupted
manifests. Record the software/manifest versions and exact S3 versions tested.

Keep recovery instructions and inventory copies in at least two independently
accessible places. Test account recovery and ensure any encryption recovery
material is available without the Mac. None of these live drills has run yet.
