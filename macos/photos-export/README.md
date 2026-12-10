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
index. To recover the archived original by ID, run:

```sh
PYTHONPATH=src python3 -m efficient_raw_photos.cli restore-local \
  --staging-dir "$pilot_dir/stage" --manifest-id MANIFEST_ID --resource-index 0 \
  --destination "$pilot_dir/recovered.jpg"
```

Use the original’s extension for the recovery filename. Staging is on the Mac
and reports zero independent backups. Retain the export until you finish the test.

The exporter accepts a single resource of PhotoKit's original-photo or
original-video type. Paired, edited, and other multi-resource items are outside
this first pilot. It saves the original bytes, resource name and type, and
Photos creation date when available. Pass `--allow-icloud` to the exporter only
if you want Photos to fetch an original that is not already local.

The exporter flushes both staging files before publishing the export folder. If
it reports a disk sync failure after creating the folder, treat the export as
unconfirmed. The archive importer can independently verify the bytes before
creating a verified archive.

Verification checks the exported bytes against the manifest and reads back the
archived file. Keep the Photos item in place during the pilot. Import, deletion,
compression, and scheduled processing are separate workflows.

## First live test

Start with known local files in the disposable account with iCloud Photos
disabled. Keep those files as references before importing them into Photos.
Run the export, archive, and restore once for each item, using a new export
folder each time. Use `cmp` to compare the PhotoKit export and the restored
file to the corresponding pre-import reference. Check that the restored files
open, that the items remain in Photos, and that retrying the archive import
returns the same manifest. Record the macOS version and results. Omit asset
identifiers and filenames from shared notes.

The macOS CI job builds the exporter, verifies the app signature, and runs its
help command. It also runs a filesystem smoke test for successful publication,
no-overwrite behavior, and write failures. Photos permissions and live export
are checked in the disposable
test library.
