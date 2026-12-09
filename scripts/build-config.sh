#!/usr/bin/env bash
# Read the platform and pinned source revisions used by both build steps.

target=${V8_TARGET:-linux-x64}
case "$target" in
  linux-x64|linux-x86|linux-arm64|linux-arm|android-arm64|android-arm|android-x86|android-x64|macos-arm64|macos-x64|ios-arm64|ios-sim-arm64|ios-sim-x64) ;;
  *) echo "Unknown V8 build target: $target" >&2; exit 1 ;;
esac

profile=${V8_PROFILE:-default}
pointer_compression=${V8_POINTER_COMPRESSION:-1}
build_d8=${V8_BUILD_D8:-0}
arm64_opt_mode=${V8_ARM64_OPT_MODE:-speed}
builtins_pgo=${V8_BUILTINS_PGO:-auto}
default_lock=default
case "$profile" in
  default) ;;
  magma)
    default_lock=magma
    case "$target" in
      android-arm64|android-arm|macos-arm64) ;;
      *) echo "Unsupported Magma SDK target: $target" >&2; exit 1 ;;
    esac
    if [[ ! "$pointer_compression" =~ ^[01]$ || ! "$build_d8" =~ ^[01]$ ]]; then
      echo "V8_POINTER_COMPRESSION and V8_BUILD_D8 must be 0 or 1." >&2
      exit 1
    fi
    if [[ "$arm64_opt_mode" != speed && ( "$target" != android-arm64 || "$arm64_opt_mode" != size ) ]]; then
      echo "V8_ARM64_OPT_MODE must be speed or, for Magma android-arm64, size." >&2
      exit 1
    fi
    if [[ "$builtins_pgo" != auto && "$builtins_pgo" != off ]]; then
      echo "V8_BUILTINS_PGO must be auto or off." >&2
      exit 1
    fi
    ;;
  *) echo "Unknown V8 profile: $profile" >&2; exit 1 ;;
esac

config_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
lock=${V8_LOCK_FILE:-"$config_root/versions/$default_lock.lock"}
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
