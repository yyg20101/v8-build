#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "$0")/.." && pwd)
# shellcheck source=scripts/build-config.sh
source "$root/scripts/build-config.sh"

case "$target" in
  macos-*|ios-*)
    if [[ "$(uname -s)" != Darwin ]]; then
      echo "Run this build on macOS with Xcode." >&2
      exit 1
    fi
    ;;
  *)
    if [[ "$(uname -s)" != Linux || "$(uname -m)" != x86_64 ]]; then
      echo "Run this build on Linux x86_64." >&2
      exit 1
    fi
    ;;
esac

jobs=${V8_BUILD_JOBS:-}
if [[ -z "$jobs" ]]; then
  if [[ "$(uname -s)" == Linux ]]; then
    jobs=$(nproc)
  else
    jobs=4
  fi
fi
if [[ ! "$jobs" =~ ^[1-9][0-9]*$ ]]; then
  echo "V8_BUILD_JOBS must be a positive integer." >&2
  exit 1
fi

retry() {
  local attempt
  for attempt in 1 2 3; do
    if "$@"; then
      return
    fi
    if (( attempt < 3 )); then
      sleep "$(( attempt * 5 ))"
    fi
  done
  return 1
}

checkout_revision() {
  local directory=$1 url=$2 revision=$3
  git init --quiet "$directory"
  git -C "$directory" remote add origin "$url"
  retry git -C "$directory" fetch --no-tags --depth=1 origin "$revision"
  git -C "$directory" checkout --quiet --detach "$revision"
}

if (( $# == 0 )); then
  mkdir -p "$root/.work"
  scratch=$(mktemp -d "$root/.work/v8-build.XXXXXXXX")
  trap 'rm -rf -- "$scratch"' EXIT
elif [[ $# == 2 && ( "$1" == --compile-only || "$1" == --prepare-only ) ]]; then
  mkdir -p -- "$2"
  scratch=$(cd -- "$2" && pwd)
else
  echo "Usage: $0 [--compile-only DIRECTORY | --prepare-only DIRECTORY]" >&2
  exit 1
fi

v8_url=https://chromium.googlesource.com/v8/v8.git
export GIT_TERMINAL_PROMPT=0
export DEPOT_TOOLS_UPDATE=0
checkout_revision "$scratch/depot_tools" \
  https://chromium.googlesource.com/chromium/tools/depot_tools.git "$depot_tools_revision"
export PATH="$scratch/depot_tools:$PATH"

cd "$scratch"
gclient config --unmanaged --name v8 "$v8_url"
case "$target" in
  android-*) printf "\ntarget_os = ['android']\n" >> .gclient ;;
  ios-*) printf "\ntarget_os = ['ios']\n" >> .gclient ;;
  linux-*) printf "\ntarget_cpu = ['%s']\n" "${target#linux-}" >> .gclient ;;
esac
checkout_revision v8 "$v8_url" "$v8_revision"
retry gclient sync --no-history --jobs "$jobs"

cd "$scratch/v8"
if [[ "$(git rev-parse HEAD)" != "$v8_revision" ]]; then
  echo "gclient checked out an unexpected V8 revision." >&2
  exit 1
fi

if [[ "$profile" == magma ]]; then
  python3 "$root/scripts/magma_config.py" patch "$PWD" --target "$target" --arm64-opt-mode "$arm64_opt_mode"
fi
if [[ "${1:-}" == --prepare-only ]]; then
  exit 0
fi

out="out/$target"
mkdir -p "$out"
if [[ "$profile" == magma ]]; then
  # Keep the pinned gclient dependency graph and runhooks for GN generation.
  (cd "$scratch" && gclient revinfo --actual) > "$out/dependency-revisions.txt"
  python3 "$root/scripts/magma_config.py" args "$target" "$pointer_compression" "$PWD" \
    --arm64-opt-mode "$arm64_opt_mode" --version-lock "$lock" --builtins-pgo "$builtins_pgo" \
    --pgo-receipt "$out/builtins-pgo.json" > "$out/args.gn"
else
  case "$target" in
  android-*)
    cp "$root/args/android.gn" "$out/args.gn"
    printf 'target_cpu = "%s"\n' "${target#android-}" >> "$out/args.gn"
    if [[ "$target" == android-arm64 || "$target" == android-x64 ]]; then
      printf 'v8_enable_sandbox = true\n' >> "$out/args.gn"
    fi
    ;;
  macos-*)
    cp "$root/args/macos.gn" "$out/args.gn"
    printf 'target_cpu = "%s"\n' "${target#macos-}" >> "$out/args.gn"
    ;;
  ios-*)
    cp "$root/args/ios.gn" "$out/args.gn"
    printf 'target_cpu = "%s"\n' "${target##*-}" >> "$out/args.gn"
    if [[ "$target" == ios-sim-* ]]; then
      printf 'target_environment = "simulator"\n' >> "$out/args.gn"
    else
      printf 'target_environment = "device"\n' >> "$out/args.gn"
    fi
    if [[ "$target" == ios-sim-x64 ]]; then
      # The iOS dispatch table reservation assumes 16-byte entries.
      printf 'v8_support_la57 = false\n' >> "$out/args.gn"
    fi
    ;;
  linux-*)
    cp "$root/args/linux.gn" "$out/args.gn"
    printf 'target_cpu = "%s"\n' "${target#linux-}" >> "$out/args.gn"
    case "$target" in
      linux-x64|linux-arm64) printf 'v8_enable_sandbox = true\n' >> "$out/args.gn" ;;
      linux-arm) printf 'arm_float_abi = "hard"\n' >> "$out/args.gn" ;;
    esac
    ;;
  esac
fi
if [[ "${V8_USE_SCCACHE:-0}" == 1 ]]; then
  printf '\ncc_wrapper = "sccache"\n' >> "$out/args.gn"
fi
v8_gn gen "$out" --fail-on-unused-args
if [[ "$profile" == magma ]]; then
  v8_gn args "$out" --list > "$out/args.full.txt"
  python3 "$root/scripts/magma_config.py" check "$target" "$pointer_compression" "$out/args.full.txt" \
    --arm64-opt-mode "$arm64_opt_mode" --pgo-receipt "$out/builtins-pgo.json"
  if [[ "$target" == android-arm64 ]]; then
    v8_gn desc "$out" //:v8_base_without_compiler cflags > "$out/args.core-cflags.txt"
    python3 "$root/scripts/magma_config.py" check-optimization "$out/args.core-cflags.txt" "$arm64_opt_mode"
  fi
fi

# Generate the public ABI header separately. V8's gc-info.cc checks
# CPPGC_ENABLE_OBJECT_SECTION_GCINFO before any header is included, so the
# engine needs the default command-line defines for this configuration.
header_out="out/sdk-$target"
mkdir -p "$header_out"
cp "$out/args.gn" "$header_out/args.gn"
printf '\nv8_generate_external_defines_header = true\n' >> "$header_out/args.gn"
v8_gn gen "$header_out" --fail-on-unused-args
third_party/ninja/ninja -C "$header_out" gen_v8_gn

if [[ "$profile" == magma && "$build_d8" != 1 ]]; then
  build_targets=(v8_monolith)
elif [[ "$target" == ios-* ]]; then
  build_targets=(obj/v8_hello_world v8_monolith)
else
  build_targets=(d8 v8_monolith)
fi
third_party/ninja/ninja -C "$out" -j "$jobs" -d keeprsp "${build_targets[@]}"

if (( $# == 0 )); then
  V8_LOCK_FILE="$lock" "$root/scripts/package-v8.sh" "$scratch"
fi
