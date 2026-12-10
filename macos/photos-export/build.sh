#!/bin/bash
set -euo pipefail

if [[ $# != 1 ]]; then
  printf 'Usage: %s NEW_APP_PATH\n' "$0" >&2
  exit 2
fi

source_dir="$(cd "$(dirname "$0")" && pwd)"
bundle="$1"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
mkdir "$stage/Contents"
mkdir "$stage/Contents/MacOS"
cp "$source_dir/Info.plist" "$stage/Contents/Info.plist"
xcrun swiftc -parse-as-library -target "$(uname -m)-apple-macosx13.0" \
  -module-cache-path "$stage/module-cache" \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker "$source_dir/Info.plist" \
  -o "$stage/Contents/MacOS/PhotosArchiveExport" \
  "$source_dir/PhotosExport.swift" "$source_dir/ExportPublication.swift"
mkdir "$bundle"
cp -R "$stage/Contents" "$bundle/Contents"
codesign --sign - --force "$bundle"
