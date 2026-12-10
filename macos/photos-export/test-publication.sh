#!/bin/bash
set -euo pipefail

source_dir="$(cd "$(dirname "$0")" && pwd)"
build_dir="$(mktemp -d)"
trap 'rm -rf "$build_dir"' EXIT

xcrun swiftc -parse-as-library -target "$(uname -m)-apple-macosx13.0" \
  -module-cache-path "$build_dir/module-cache" \
  -o "$build_dir/export-publication-test" \
  "$source_dir/ExportPublication.swift" "$source_dir/tests/ExportPublicationTest.swift"
"$build_dir/export-publication-test"
