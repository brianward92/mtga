#!/usr/bin/env bash
# Compile the native helper into build/native (macOS only). Without it, the
# app reports that Arena cannot be located and keeps the overlay hidden.
#
# The helper is built for arm64 macOS 14.0, the oldest system with
# SCScreenshotManager. Without -target, swiftc records the build host's macOS
# as the minimum, and the helper would not start on older systems.
# MACOS_MIN must equal build.mac.minimumSystemVersion in package.json.
set -euo pipefail
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")/.."
[ "$(uname)" = "Darwin" ] || { echo "[native] not macOS, skipping"; exit 0; }
command -v swiftc >/dev/null || { echo "[native] swiftc missing, skipping helper build"; exit 0; }
mkdir -p build/native
MACOS_MIN=14.0
SRC=native/arena-window-watch.swift
OUT=build/native/arena-window-watch
# Rebuild when the source or this script (its target) is newer than the helper.
if [ ! -x "$OUT" ] || [ "$SRC" -nt "$OUT" ] || [ "$SELF" -nt "$OUT" ]; then
  swiftc -O -target "arm64-apple-macos$MACOS_MIN" -o "$OUT" "$SRC"
  echo "[native] built $OUT for arm64 macOS $MACOS_MIN"
fi
