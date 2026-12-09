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

Use a sample address such as `beta@example.com` for a local trial. For the
HTTP integration tests, run:

```sh
PYTHONPATH=src python3 -m unittest discover -s web -v
```

The landing page accepts local test signups. To package the landing page and
interactive demo for static hosting, build into a new directory:

```sh
python3 web/build_preview.py /path/to/new/dist
```

Deploy the output as a static site. The hosted preview replaces the local signup
form with a beta status message. The build includes only the marketing pages
and their assets. Signup storage, the archive dashboard, and personal media
stay local.

## Personal archive

```sh
PYTHONPATH=src python3 web/archive_dashboard.py --demo
```

Open [the private dashboard](http://127.0.0.1:8766). To browse your own inventory,
replace `--demo` with `--archive-dir /path/to/archive`. A Mac staging directory
created with the CLI can also be viewed here. Use the sidebar to filter the
inventory and the column headers to sort it. Select a video to see its record
IDs and playback when a viewing copy is available. To discover S3 recovery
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
The dashboard does not expose credentials, archives, or viewing files to the
landing page.
