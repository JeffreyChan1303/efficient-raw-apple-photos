# Product landing page and archive dashboard

From the repository root, run:

```sh
python3 web/server.py
```

Open [the product landing page](http://127.0.0.1:8765). The preview server listens
only on loopback. It stores beta subscribers' emails and UTC timestamps in
`web/state/waitlist.sqlite`. Duplicate addresses share one entry. Use
`--database` to choose another private location or `--port` to choose a different port.

Use a sample address such as `beta@example.com` for a local trial. For the
HTTP integration tests, run:

```sh
PYTHONPATH=src python3 -m unittest discover -s web -v
```

The landing page preview accepts local test signups. Public hosting, sending
emails, billing, Photos access, and media uploads are outside this prototype.

## Personal archive

```sh
PYTHONPATH=src python3 web/archive_dashboard.py --demo
```

Open [the private dashboard](http://127.0.0.1:8766). To browse your own inventory,
replace `--demo` with `--archive-dir /path/to/archive`. To discover S3 recovery
records, add `--s3-bucket BUCKET --s3-owner ACCOUNT_ID --allow-s3-read` with
read-only AWS credentials and boto3 installed. Use `--aws-profile PROFILE` if
your archive has a dedicated profile. The dashboard reads recovery records once
at startup. Receipts show recorded versions. They do not verify current S3
availability or request a restore.

For playback, pass `--viewing-dir /path/to/viewing-copies`. The server plays
local copies you place there under `<original SHA-256>.mov`. The dashboard
does not expose credentials, archives, or viewing files to the landing page.
