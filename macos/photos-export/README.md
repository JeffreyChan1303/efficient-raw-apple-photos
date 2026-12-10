# Mac Photos exporter

This optional developer pilot reads a selected original through Apple PhotoKit.
It uses the System Photo Library of the macOS account running it. Use an account
with a disposable System Photo Library for the first live test. Add one ordinary
unedited photo and one ordinary unedited video to that library.

From the repository root, build with the Apple command-line developer tools on
macOS 13 or later:

```sh
pilot_dir="$(mktemp -d)"
bash macos/photos-export/build.sh "$pilot_dir/PhotosArchiveExport.app"
exporter="$pilot_dir/PhotosArchiveExport.app/Contents/MacOS/PhotosArchiveExport"
"$exporter" recent 10
```

macOS may ask for Photos permission. Recent results contain identifiers and
filenames. Use the identifier of an item marked eligible:

```sh
"$exporter" export 'ASSET_ID' "$pilot_dir/export"
mkdir "$pilot_dir/stage"
PYTHONPATH=src python3 -m efficient_raw_photos.cli archive-photos-export \
  --source-folder "$pilot_dir/export" --staging-dir "$pilot_dir/stage"
```

Use an external archive configuration in place of the staging option to archive
to a configured external drive. The command reports a manifest ID and resource
index for the existing `restore-local` command. Staging is on the Mac and
reports zero independent backups. The export is a separate temporary copy that
you can retain until you finish the test.

The exporter accepts a single resource of PhotoKit's original-photo or
original-video type. Paired, edited, and other multi-resource items are outside
this first pilot. It saves the original bytes, resource name and type, and
Photos creation date when available. Pass `--allow-icloud` to the exporter only
if you want Photos to fetch an original that is not already local.

Verification checks the exported bytes against the manifest and reads back the
archived file. Keep the Photos item in place during the pilot. Import, deletion,
compression, and scheduled processing are separate workflows.
