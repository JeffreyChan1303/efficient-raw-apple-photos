# Safety invariants and threat model

This software is not yet authorized to handle the user's library. The executable
surface defaults to a dry-run plan and also exposes synthetic testing and explicitly
selected local file recovery. No PhotoKit mutation or deletion APIs exist.

## Invariants

1. Never delete Photos assets or empty Recently Deleted. No optional deletion mode.
2. Never modify archived original bytes. Never overwrite a conflicting archive.
3. A checksum is evidence of matching bytes, not evidence of a complete asset.
4. Two independent original backups are required before review eligibility.
5. HDD verification rereads bytes; cloud verification uses S3 checksums and exact
   versions. ETags and user-defined checksum metadata are not verification.
6. Upload verification is distinct from restoration. Require successful restore
   tests from both media before enabling recommendations. Conservatively require
   each asset's full resource set to be restored and checked before eligibility.
7. A successful import is not proof of cloud sync. Unknown sync means ineligible.
8. External HDD identity is a persistent UUID, not a volume label. Missing,
   internal, symlinked or ambiguous mounts fail closed; never create fallbacks.
9. Failures and unknown evidence cannot advance a job's state. Partial files,
   uploads and missing manifests never count as independent verified backups.
10. Recovery cannot depend solely on SQLite or application source code.
11. Credentials, personal media and manifests never belong in Git or ordinary logs.
12. Real Photos changes and billable operations require explicit user approval.

The foundation enforces these by withholding live pipeline and recommendation
capabilities, plus concrete local/S3 checks. It does NOT claim that all future
pipeline invariants have already been implemented.

## Threats and responses

| Failure | Current defense | Remaining validation/work |
| --- | --- | --- |
| Corrupt source or archive | Length/SHA-256 comparisons, immutable object publication | Real-media completeness and periodic scrubbing |
| Missing/wrong HDD | UUID/external/mount checks, pinned descriptors | Physical unplug, remount, sleep and filesystem testing |
| Source changes mid-copy | Copy hash compared to predeclared identity | Coordinated Photos inventory snapshot |
| Disk full/crash | Unpublished partials, flush, exclusive publish; rerun verifies existing files | Power-loss tests on actual enclosure and filesystem |
| Duplicate jobs | Content-addressed files, unique manifest IDs, conditional cloud PUT | Durable coordinator and Photos import reconciliation |
| Expired credentials/network loss | Propagate errors; reconcile existing cloud object on retry | Real SDK/service contract tests, bounded retry/backoff |
| Wrong S3 object/version | Full checksum/type/length/class checks, version receipt | Real single PUT and multipart service validation |
| Lost database/source | Plain files plus self-describing JSON inventory | Cloud inventory discovery and bulk reconstruction |
| Accidental cloud deletion | Versioning required by prototype | IAM policy deployment/review, Object Lock retention approval |
| Ransomware/admin compromise | No overwrite logic; no delete API | Offline HDD practices, separate recovery credentials and Object Lock |
| Lost AWS access/encryption keys | No custom KMS keys in prototype | Account recovery plan; assess SSE-S3 versus KMS trade-offs |
| Metadata or color loss | Live processing unavailable | Native integration and visual/metadata fixture suite |
| Logs/Git leak data | Logs omit exception text; ignore common data paths | Release-time secret scans and review of staged paths |

Local malicious administrator/root compromise is not prevented by file
permissions. Checksums in unsigned manifests detect accidental corruption when
anchored by independent copies; they do not authenticate against an attacker who
can rewrite all copies. Consider signed inventories with separately stored keys
before treating this as tamper-resistant.

## AWS protection design (not deployed)

Separate archive writer and restore reader roles. Limit resources to the archive
bucket/prefix. Writer needs conditional PutObject, GetObject attributes/HEAD and
GetBucketVersioning and the permissions to upload and list parts under the archive prefix. Recovery
needs RestoreObject and version-specific reads. Do not grant DeleteObject,
DeleteObjectVersion, PutLifecycleConfiguration, suspension of versioning, or
BypassGovernanceRetention to the application. Enforce TLS and public-access
blocking at the bucket. Validate policies with AWS tools before live rollout.

Use bucket versioning; keep exact version IDs in replicated manifests. Review
Object Lock with the user: governance allows designated bypass permissions;
compliance retention is stronger and cannot be shortened during the retention
period. Retention affects cost and operational recovery. Do not enable either
mode or deploy lifecycle rules without explicit approval. Avoid automatic expiry
of originals or manifests. Budget alarms inform; they are not a spending cap.
