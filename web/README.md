# Product landing page and archive dashboard

From the repository root, run:

```sh
python3 web/server.py
```

Open [the product landing page](http://127.0.0.1:8765). The preview server listens
only on loopback. It stores beta subscribers' emails and UTC timestamps in
`web/state/waitlist.sqlite`. Duplicate addresses share one entry. Use
`--database` to choose another private location or `--port` to choose a different port.
The public-facing [pipeline demo](http://127.0.0.1:8765/demo) describes the
workflow with an example and serves no media.
The [sample archive](http://127.0.0.1:8765/sample/) uses fictional filenames and
backup receipts to show how search, backup filters, and recovery details work.

Use a sample address such as `beta@example.com` for a local trial. For the
HTTP integration tests, run:

```sh
PYTHONPATH=src python3 -m unittest discover -s web -v
```

The landing page accepts local test signups. For a static preview without a
hosted waitlist, build the marketing pages into a new directory:

```sh
python3 web/build_preview.py /path/to/new/dist
```

For the hosted waitlist build, use `python3 web/build_hosted.py /path/to/new/dist`.
The Worker requires a D1 binding named `DB` and the SQL migration in `web/drizzle`.
It stores the email and signup time, treats repeat signups as success, and uses
its own database. The archive dashboard, personal media, and local SQLite file
are excluded from both builds. The deployed Site is owner-only while in review.

Run `node --test web/test_hosted_waitlist.mjs` with Node.js 22.13 or newer to
exercise the Worker with SQLite and the same migration used for hosting.

## Personal archive

```sh
PYTHONPATH=src python3 web/archive_dashboard.py --demo
```

Open [the private dashboard](http://127.0.0.1:8766). To browse your own inventory,
replace `--demo` with `--archive-dir /path/to/archive`. A Mac staging directory
created with the CLI can also be viewed here. Use the sidebar to filter the
inventory and the column headers to sort it. Select **Photos** for supported
photo originals. Select a video to see its record IDs and playback when a
viewing copy is available. To discover S3 recovery
records, add `--s3-bucket BUCKET --s3-owner ACCOUNT_ID --allow-s3-read` with
read-only AWS credentials and boto3 installed. Use `--aws-profile PROFILE` if
your archive has a dedicated profile. Reload the dashboard to pick up newly
archived local files. The dashboard reads S3 recovery records once at startup.
Receipts show recorded versions. They do not verify current S3
availability or request a restore.

For playback, pass `--viewing-dir /path/to/viewing-copies`. The server plays
local copies stored under `<original SHA-256>.mov`. The `viewing-copy` CLI
can name and check these copies against a selected manifest and resource index.
The selected video's **Download viewing copy** button saves a named local file
for AirDrop or manual import. Verify playback and capture details on the iPhone.
The inspector compares the archived original and viewing copy sizes. Potential
space savings show the difference between the files before any changes in Photos.
Choose **Without viewing copy** to find videos in the local inventory with no
viewing file in the configured viewing directory.
If the item has a local archive record, **Download verified original** restores
the full-quality file after checking the archived bytes against the manifest.
It prepares one download at a time, using temporary disk space on the Mac equal
to the original’s size in addition to space for the browser download. For a
direct restore to a chosen drive or to retrieve an S3-only original, use the CLI.
Use **Check checksum** to read and verify a local original in place. The
result covers the selected original at the time of the check. It does not
create a download, allocate a second copy, or verify any S3 backup.
The dashboard does not expose credentials, archives, or viewing files to the
landing page.
