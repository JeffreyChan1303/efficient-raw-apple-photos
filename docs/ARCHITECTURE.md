# Architecture decision: archive engine with a narrow native Photos adapter

Decision date: 2026-12-04. Status: foundation implemented; integration proposed.

## Usage and ownership

The CLI exposes `erap plan`, `erap demo`, and explicit `erap restore-local`. Live archival workflows
will be separate explicit commands after test-media and cost approval. A caller
should eventually submit an asset inventory, not coordinate individual copies.

A `Resource` identifies untouched bytes with SHA-256, length, original filename
and role. A `Manifest` groups the resources of one asset with metadata. The
manifest is an inventory, never proof of successful backups. `UploadReceipt`
identifies a specific S3 bucket/key/version and explicitly says it verifies
upload checksums only. SQLite is an index, not the sole record of provenance.

| Owner | Contract |
| --- | --- |
| Model | Validate identities and encode/decode portable inventory |
| Local store | Publish only flushed and independently reread matching bytes |
| Volume adapter | Open an existing archive directory on the expected external device |
| S3 adapter | Conditional upload, checksum response comparison, version-specific access |
| Catalog | Index immutable manifests transactionally; permit reconstruction |
| Future Photos adapter | Inventory and export all supported resources; import copies only |
| Future coordinator | Durable jobs, per-resource evidence, retries, approval boundaries |
| Future recommendation policy | Derive eligibility from current evidence, never a user-set flag |

Dependencies point from adapters toward the identity model. No model import
initializes PhotoKit, AWS, disk probing or a database.

## Designs considered

1. **Python plus a small Swift/PhotoKit adapter (chosen).** Python supports the
   archival/test/AWS tooling without requiring Photos access during development.
   A native component owns permissions, supported resource export, Core Image,
   AVFoundation and eventual imports. This introduces an IPC/version boundary,
   but keeps library writes out of the archival engine.
2. **One all-Swift application.** Attractive native integration and distribution,
   but a larger initial implementation burden for archival state, AWS tooling
   and failure injection. Reconsider after the file and evidence contracts settle.
3. **Python plus osxphotos for everything.** Useful for metadata discovery/export,
   but database schema dependence should not be the primary correctness boundary.
   Consider a pinned, read-only osxphotos enrichment adapter only where official
   APIs lack data. Never write the Photos database directly.

No server, queue service or background scheduler is required for the foundation.

## Local write protocol (implemented)

1. Open the existing archive directory through a verified mount descriptor.
2. Address each file by SHA-256. If present, reread and verify; corruption blocks
   progress and is never silently overwritten.
3. Write a unique partial file on the same filesystem. Hash during copy and
   reject source changes, unexpected lengths and I/O errors.
4. Flush file data, request full sync on macOS, close, and reread from disk.
5. Publish by exclusive hard link. A racing writer cannot overwrite an object;
   verify the winner. Sync the directory. Clean up only our own partial file.
6. Publish the manifest only after every declared resource passes verification.
7. Index the manifest. A crash before indexing is repaired by a manifest scan.

Open directory descriptors avoid redirecting writes into `/Volumes/...` on the
internal disk after a normal unmount. The code never creates a mount directory.
Hardware/filesystem semantics still need real validation. Filesystems without
hard-link or flush support fail closed; choose and test an appropriate filesystem
before enrolling a drive. A forced disconnect should produce an error, not a
fallback location. A successful OS read-back cannot prove persistence against
lying firmware or future hardware failure.

Abandoned `.partial-*` files from abrupt process death are not valid objects.
They may consume space; automatic cleanup is intentionally not implemented.

## Target processing flow (not implemented)

Inventory -> complete resource export -> HDD verification -> S3 upload verification
-> independent manifest replication -> HDD and S3 restoration tests -> derivative
render/decode validation -> replacement import/re-export comparison -> cross-device
sync evidence -> review-only eligibility. Each transition needs a durable receipt.
Failure or unknown state stops progression. Reconciliation examines external
state after a crash instead of assuming an operation failed or succeeded.

Resource inventories must remain stable across export; an edit during export
invalidates the attempt. Import reconciliation needs an operation ID and a
recoverable marker because a crash after PhotoKit commits but before SQLite
commits must not cause duplicate imports. This remains a release blocker.

Future manifests must include library identity, original and replacement asset
identifiers, content hashes, original filenames, all resource roles, metadata,
codec/render parameters, versioned S3 locations and verification timestamps.
Record those as new immutable revisions; never mutate recovery history in place.
The archival API writes a recovery record to HDD and S3 Standard under
`recovery/<record-sha256>.json`. It includes the manifest and all exact S3 object
versions. Retrying after a lost response checks existing content-addressed objects.
Recovery records assert upload verification only. Independent inventory snapshots,
restore-job receipts and real service validation remain release gates.

## Multipart upload

The recovery coordinator uses a single PUT for small originals and sends larger
originals from a seekable HDD object in 64 MiB parts. It verifies full-file SHA-256
before starting S3 work and rechecks any part it reads for upload. A SQLite
journal records the upload ID before any parts are sent. A local file lock
serializes processes using the same journal.

On retry, the adapter asks S3 which parts exist and reuses a part only if
its length and SHA-256 match the HDD inventory. It completes with the ordered
part checksums and a create-only condition, then verifies the composite checksum,
length, storage class and exact version with HEAD. A lost completion response is
reconciled by checking the published object on the next attempt. After a confirmed
409 conflict, the next attempt can start a new multipart upload.

A crash after S3 issues an upload ID but before the journal records it can leave
an incomplete upload. Journal loss can do the same. An approved AWS lifecycle
rule limited to incomplete multipart uploads can bound the cost of those parts.
Completed originals are outside that rule. No lifecycle configuration was applied.

## Compression and metadata design

Defaults: 12 MP HEIC, high visual quality; 1080p HEVC around 8 Mbps. These are
configuration values only in this release. Do not recompress efficient files.

Core Image/AVFoundation are the preferred rendering boundary. A RAW export is
archival data; an HEIC render is a derivative and must never replace it on disk.
Preserve profile, orientation, capture time, timezone and GPS; copy supported
Photos fields and album memberships after import, then read them back. Preserve
all other known metadata in manifests even if Photos cannot accept it.

HDR/Log requires an explicit color pipeline, transfer-function identification,
metadata verification and visual test fixtures. Do not merely change codec or
strip HDR tags. Skip unknown profiles, unsupported edit stacks, Live Photos,
paired assets and special video modes until their full-resource tests pass.

## Remaining risks

No local Photos success callback is treated as proof of iCloud arrival. Apple API
availability varies by deployment OS. An independent device check is likely
needed; until evidence requirements are resolved, recommendation output stays
empty. Complete edit history, album behavior, shared libraries and cloud-only
resources require dedicated fixtures. The proposed Swift boundary is not yet
implemented or validated against a test Photos library.
