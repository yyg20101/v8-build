#!/usr/bin/env bash
# Read the platform and pinned source revisions used by both build steps.

target=${V8_TARGET:-linux-x64}
case "$target" in
  linux-x64|linux-x86|linux-arm64|linux-arm|android-arm64|android-arm|android-x86|android-x64|macos-arm64|macos-x64|ios-arm64|ios-sim-arm64|ios-sim-x64) ;;
  *) echo "Unknown V8 build target: $target" >&2; exit 1 ;;
esac

config_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
lock=${V8_LOCK_FILE:-"$config_root/versions/default.lock"}
if [[ "$lock" != /* ]]; then
  lock="$PWD/$lock"
fi

v8_gn() {
  case "$target" in
    macos-*|ios-*) buildtools/mac/gn "$@" ;;
    *) buildtools/linux64/gn "$@" ;;
  esac
}
read -r version v8_revision depot_tools_revision extra < "$lock"
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?$ ||
      ! "$v8_revision" =~ ^[0-9a-f]{40}$ ||
      ! "$depot_tools_revision" =~ ^[0-9a-f]{40}$ ||
      -n "$extra" ]]; then
  echo "Expected a V8 version and two full Git revisions in $lock." >&2
  exit 1
fi
