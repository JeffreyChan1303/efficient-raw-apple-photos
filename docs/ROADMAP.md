# Roadmap and release gates

## Manual pilot

Use disposable exports to verify a full-quality original can be archived and
recovered and that a smaller copy can be brought into Photos with the right
capture date and location. On an iPhone, check that the imported copy can surface
in Featured Photos or an automatically generated Memory. Selection may change
over time. Keep the existing Photos originals during the pilot.

The manual commands support staging on the Mac, optional replication to an
approved S3 bucket, restoration, and manifest-linked viewing copies. The
private dashboard can browse these records during the pilot. The remaining
validation needs a real encode and Photos import, an external drive, and a live
S3 round trip.

## Phase 1: safe foundation

Implemented: modular Python core, strict dry-run CLI/configuration, generated-data
proof of concept, local immutable writes/restores, manifest index, isolated S3
prototype and failure tests. Architecture, research, safety and recovery guidance
are in this directory. This is not a production-ready macOS application.

## Phase 2: dependable archival engine

Implemented and tested with synthetic files and a fake S3 client: replicated
versioned recovery records, HDD-first fallback, streamed recovery from S3, a
manifest-based local restore CLI, journaled multipart upload with SHA-256
part and composite checksum verification, and cloud-only discovery and catalog
reconstruction from pinned versions of recovery records.
Journaled replication records per-resource upload receipts and recovery record
publication, including exact S3 versions, attempt counts, errors and timestamps.
Optional restore journaling records requests, status observations, and
verification evidence for HDD and S3 restores.
The foreground `scrub-local` command checks HDD objects for one manifest or all
manifests on the selected archive.
CI exercises the S3 request shapes with a pinned boto3 and botocore pair,
including multipart resume, versioned restores and recovery-record pagination.

Before processing real media:

- Validate multipart behavior, response headers and restores in an approved test bucket.
  Review an S3 lifecycle rule for abandoned incomplete uploads.
- Schedule archive-wide scrubbing and add backup health expiry.
- Enroll a real HDD by UUID; test unplug/replug, wrong volume with the same label,
  full disk, sleep/wake, sudden process exit and the selected filesystem/enclosure.
- Create reviewed IaC with versioning, IAM separation, TLS enforcement, public
  blocking and optional approved Object Lock. Review cost/retention consequences.
- Pin dependency versions; run official SDK contract tests and approved live
  AWS round trips. Test restart recovery at every commit boundary.

## Phase 3: PhotoKit and compression

Build a signed/permission-aware Swift adapter. Begin with read-only inventory in
an explicitly selected test library. Validate export completion and resource
completeness, including cloud-only originals and concurrent edits. Never change
the Photos database. Preserve unsupported metadata in sidecars/manifests.

Implement Core Image HEIC and AVFoundation/VideoToolbox HEVC after fixtures cover
orientation, profiles, frame rates, audio, capture times, GPS and color rendering.
Keep unsupported Live Photos, edited/paired/burst/HDR/Log/cinematic/spatial assets
out of processing until each support claim has end-to-end tests.

Import derivatives only after approval, reconcile interrupted imports without
duplicates, re-export and validate the replacement. Establish a verified mapping
that survives database loss. Resolve independent iCloud/device sync evidence.
Do not enable recommendations until full-resource backups, independent manifests
and both local/cloud restoration tests pass. No deletion implementation, ever.

## Phase 4: daily operation

Add an opt-in user launchd agent after foreground workflows are dependable.
Use a single-run lock, bounded retries, sleep/wake-safe resume and explicit disk
availability reporting. Never treat a missed run as success. Add private JSON
summaries, health reports, backlog estimates, storage costs and budget alerts.
Installing a scheduler is a separate user decision; none is installed now.

## Phase 5: local interface

Menu bar app or loopback-only dashboard over the same coordinator. Show verified
bytes and actual outcomes, not optimistic estimates. Distinguish potential
viewing-copy savings from storage actually freed by the user's manual action.
Expose archive search, restore queues, validation failures and configuration.
Do not turn unknown sync/backup state into a reassuring green indicator.
