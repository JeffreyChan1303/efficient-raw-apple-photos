# Validation record — 2026-12-04

Executed on the development Mac using Python 3.9.6:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPYCACHEPREFIX=.test-cache python3 -m compileall -q src tests
PYTHONPATH=src python3 -m efficient_raw_photos.cli --config config.example.json
PYTHONPATH=src python3 -m efficient_raw_photos.cli demo
```

Results: **57 tests passed**, bytecode compilation passed, default/example-config
plan remained dry-run, synthetic demo verified 483,328 bytes and reconstructed
one manifest. The demo correctly reported zero independent backups and no removal
recommendations. pytest was not installed or run; tests use unittest and can also
be collected by pytest.

Coverage includes malformed manifests/configuration, traversal/symlinks,
corruption, source changes, failed read-back, injected insufficient-storage and
I/O errors, no-overwrite restores, duplicate retries, transactional catalog
rollback, reconstruction, wrong/missing/internal volume rejection, mocked AWS
checksum/versioning/credential errors, lost upload response, duplicate restore
requests, restore readiness and corrupt downloads. A subprocess really exits
mid-copy without cleanup, then the parent successfully retries the archive.
Phase 2 tests also cover cloud-only recovery without local records, retry after
recovery-record replication fails, partial cloud reads, corrupt cloud and HDD
copies, duplicate resource bytes, and the local restore CLI with a test adapter.
Multipart tests cover a 65 MiB synthetic object, lost part and completion
responses, paginated resume, expired upload IDs, a conflicting completion,
source and composite checksum mismatches, concurrent access to the journal, and
recovery through a separately read recovery record.

Physical power loss, filesystem durability, sleep/wake, real HDD disconnects,
real boto3/service calls, actual Photos assets and iCloud synchronization are
**not validated**. No personal media, Photos library, external disk or AWS account
was accessed. There is no scheduled process or live cloud infrastructure.

The first compileall attempt used Apple's protected system cache path and failed
on permission errors. Rerunning with a project-local cache passed.

## Follow-up validation

GitHub Actions exercises the installed AWS SDK with stubbed responses, including
multipart creation and resume, restores of pinned versions, and pagination.
Live service responses, physical HDD behavior, and Photos remain unverified.
