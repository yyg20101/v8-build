#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 ]]; then
  echo "Usage: $0 BUILD_DIRECTORY" >&2
  exit 1
fi

root=$(cd -- "$(dirname -- "$0")/.." && pwd)
# shellcheck source=scripts/build-config.sh
source "$root/scripts/build-config.sh"
build_root=$(cd -- "$1" && pwd)
if [[ "$profile" == magma ]]; then
  exec python3 "$root/scripts/package_magma.py" "$build_root" "$target" "$lock" "$pointer_compression" \
    --arm64-opt-mode "$arm64_opt_mode" --builtins-pgo "$builtins_pgo"
fi
package_work=$(mktemp -d "$build_root/package.XXXXXXXX")
trap 'rm -rf -- "$package_work"' EXIT

cd "$build_root/v8"
if [[ "$(git rev-parse HEAD)" != "$v8_revision" ]]; then
  printf 'The compiled V8 checkout does not match %s.\n' "$v8_revision" >&2
  exit 1
fi
out="out/$target"
header_out="out/sdk-$target"

package_name="v8-$version-$target"
package="$package_work/$package_name"
install_file() {
  mkdir -p -- "$(dirname -- "$3")"
  install -m "$1" -- "$2" "$3"
}
link_target=d8
if [[ "$target" == ios-* ]]; then
  link_target=obj/v8_hello_world
else
  install_file 755 "$out/d8" "$package/bin/d8"
fi
if [[ "$target" == linux-* ]]; then
  install_file 644 "$out/icudtl.dat" "$package/bin/icudtl.dat"
fi
install_file 644 "$out/obj/libv8_monolith.a" "$package/lib/libv8_monolith.a"
install_file 644 "$out/args.gn" "$package/args.gn"
example=samples/hello-world.cc
if [[ "$target" == ios-* ]]; then
  example="$root/examples/ios-hello-world.cc"
fi
install_file 644 "$example" "$package/examples/hello-world.cc"
cp -R include "$package/include"
install_file 644 "$header_out/gen/include/v8-gn.h" "$package/include/v8-gn.h"

llvm="$PWD/third_party/llvm-build/Release+Asserts/bin"
third_party/ninja/ninja -C "$out" -t commands -s "$link_target" > "$package_work/link.txt"
python3 "$root/scripts/package-runtime.py" "$out" "$package_work/link.txt" \
  "$llvm/llvm-ar" "$package/lib/libv8_runtime.a" "$package_work/driver-flags.txt" "$target"
cxx_flags=(-stdlib=libc++)
if [[ "$target" != ios-* ]]; then
  mkdir -p "$package/libcxx/include"
  cp -R third_party/libc++/src/include/. "$package/libcxx/include/"
  cp -R third_party/libc++abi/src/include/. "$package/libcxx/include/"
  cp buildtools/third_party/libc++/{__assertion_handler,__config_site} "$package/libcxx/include/"
  "$v8_gn" desc "$out" //:d8 defines |
    sed -n 's/^[[:space:]]*_LIBCPP_/-D_LIBCPP_/p' > "$package/libcxx/defines.rsp"
  grep -q '^-D_LIBCPP_HARDENING_MODE=' "$package/libcxx/defines.rsp"
  cxx_flags=(-nostdinc++ -nostdlib++ @libcxx/defines.rsp -isystem libcxx/include)
fi

mkdir "$package/licenses"
cp LICENSE* "$package/licenses/"
find third_party buildtools \( -name .git -o -name .cipd \) -prune -o \
  -type f \( -name 'LICENSE*' -o -name 'COPYING*' -o -name 'NOTICE*' -o -name 'COPYRIGHT*' \) \
  -exec bash -e -c '
    licenses=$1
    shift
    for file in "$@"; do
      mkdir -p "$licenses/${file%/*}"
      cp -- "$file" "$licenses/$file"
    done
  ' bash "$package/licenses" '{}' +

compiler="$llvm/clang++"
target_flags=()
link_libraries=(-pthread -ldl)
run_binary=(command)
if [[ "$target" == android-* ]]; then
  interpreter=/system/bin/linker
  page_size=4096
  case "$target" in
    android-arm64)
      abi=arm64-v8a
      triple_prefix=aarch64-linux-android
      machine=AArch64
      ;;
    android-arm)
      abi=armeabi-v7a
      triple_prefix=arm-linux-androideabi
      machine=ARM
      ;;
    android-x86)
      abi=x86
      triple_prefix=i686-linux-android
      machine='Intel 80386'
      ;;
    android-x64)
      abi=x86_64
      triple_prefix=x86_64-linux-android
      machine='Advanced Micro Devices X86-64'
      ;;
  esac
  if [[ "$target" == android-arm64 || "$target" == android-x64 ]]; then
    interpreter=/system/bin/linker64
    page_size=16384
  fi
  ndk="$PWD/third_party/android_toolchain/ndk"
  ndk_sysroot="$ndk/toolchains/llvm/prebuilt/linux-x86_64/sysroot"
  android_triple=$(grep -oE -- "--target=${triple_prefix}[0-9]+" "$package_work/link.txt" | sort -u)
  if [[ ! "$android_triple" =~ ^--target=${triple_prefix}[0-9]+$ ]]; then
    echo "Expected one Android NDK target for $abi in the d8 link command." >&2
    exit 1
  fi
  mapfile -t library_paths < <(sed -n '/^-L/p' "$package_work/driver-flags.txt")
  target_flags=("$android_triple" "--sysroot=$ndk_sysroot" "${library_paths[@]}")
  if [[ "$target" == android-arm ]]; then
    target_flags+=(-march=armv7-a -mfloat-abi=softfp -mfpu=neon)
  fi
  {
    sed '/^-L/d' "$package_work/driver-flags.txt"
    printf '%s\n' -Wl,-z,relro "-Wl,-z,max-page-size=$page_size" "-Wl,-z,common-page-size=$page_size" \
      -pthread -ldl -llog -landroid -lm
  } > "$package/libcxx/android-link.rsp"
  link_libraries=(@libcxx/android-link.rsp)
elif [[ "$target" == macos-* || "$target" == ios-* ]]; then
  case "$target" in
    macos-*) apple_sdk=macosx; apple_platform=MACOS ;;
    ios-sim-*) apple_sdk=iphonesimulator; apple_platform=IOSSIMULATOR ;;
    ios-*) apple_sdk=iphoneos; apple_platform=IOS ;;
  esac
  apple_arch=${target##*-}
  if [[ "$apple_arch" == x64 ]]; then
    apple_arch=x86_64
  fi
  apple_target=$(grep -oE -- '(--target=|-target )[a-zA-Z0-9_.-]+' "$package_work/link.txt" |
    sed -E 's/^--target=|^-target //' | sort -u)
  if [[ ! "$apple_target" =~ ^$apple_arch-apple-(macos|ios)[0-9a-z.-]*$ ]]; then
    printf 'Unexpected Clang target for %s: %s\n' "$target" "$apple_target" >&2
    exit 1
  fi
  target_flags=("--target=$apple_target" -isysroot "$(xcrun --sdk "$apple_sdk" --show-sdk-path)")
  if [[ "$target" == macos-* ]]; then
    macos_min=$(grep -oE -- '-mmacos-version-min=[0-9.]+' "$package_work/link.txt" | sort -u)
    target_flags+=("$macos_min")
  fi
  sed '/^-L/d' "$package_work/driver-flags.txt" > "$package/apple-link.rsp"
  link_libraries=(@apple-link.rsp)
elif [[ "$target" == linux-* ]]; then
  case "$target" in
    linux-x64)
      elf_class=ELF64
      machine='Advanced Micro Devices X86-64'
      ;;
    linux-x86)
      elf_class=ELF32
      machine='Intel 80386'
      target_flags=(-m32)
      ;;
    linux-arm64)
      elf_class=ELF64
      machine=AArch64
      target_flags=(--target=aarch64-linux-gnu)
      ;;
    linux-arm)
      elf_class=ELF32
      machine=ARM
      # Match the target spelling of the pinned Clang compiler-rt directory.
      target_flags=(--target=armv7-unknown-linux-gnueabihf -march=armv7-a -mfloat-abi=hard -mfpu=neon)
      run_binary=(qemu-arm -cpu cortex-a15 -L /usr/arm-linux-gnueabihf)
      ;;
  esac
  if [[ "$target" == linux-arm* ]]; then
    sysroot=$(sed -n 's/^--sysroot=//p' "$package_work/driver-flags.txt" | sort -u)
    if [[ ! -d "$sysroot" ]]; then
      echo "Expected one Linux sysroot in the d8 link command for $target." >&2
      exit 1
    fi
    target_flags+=("--sysroot=$sysroot" --rtlib=compiler-rt --unwindlib=libgcc)
  fi
fi
{
  printf 'V8_VERSION=%s\nV8_COMMIT=%s\nDEPOT_TOOLS_COMMIT=%s\nBUILD_TARGET=%s\n' \
    "$version" "$v8_revision" "$depot_tools_revision" "$target"
  if [[ "$target" == android-* ]]; then
    printf 'ANDROID_ABI=%s\nANDROID_API=%s\n' "$abi" "${android_triple##*[!0-9]}"
    sed -nE 's/^[[:space:]]*android_ndk_version = "([0-9]+@)?([^"]+)".*/ANDROID_NDK_VERSION=\2/p' \
      build/config/gclient_args.gni
  elif [[ "$target" == macos-* || "$target" == ios-* ]]; then
    printf 'APPLE_TARGET=%s\nAPPLE_SDK=%s\nAPPLE_SDK_VERSION=%s\n' \
      "$apple_target" "$apple_sdk" "$(xcrun --sdk "$apple_sdk" --show-sdk-version)"
    xcodebuild -version
  fi
  "$compiler" --version
} > "$package/BUILD-INFO.txt"

deliverables="$package_work/dist"
mkdir "$deliverables"
archive="$package_name.tar.gz"
tar -czf "$deliverables/$archive" -C "$package_work" "$package_name"

# Verify what was packaged from a directory outside the V8 checkout.
mkdir "$package_work/test"
tar -xzf "$deliverables/$archive" -C "$package_work/test"
cd "$package_work/test/$package_name"
link_example() {
  "$compiler" "${target_flags[@]}" "$@" -std=c++20 -fno-exceptions -fno-rtti \
    -fuse-ld=lld -DV8_GN_HEADER "${cxx_flags[@]}" -I. -Iinclude examples/hello-world.cc \
    lib/libv8_monolith.a lib/libv8_runtime.a "${link_libraries[@]}"
}

if [[ "$target" == android-* ]]; then
  link_example -fPIC -shared -Wl,--no-undefined -o lib/libv8-link-test.so
  "$llvm/llvm-readelf" -h -lW bin/d8 > "$package_work/android-d8.txt"
  "$llvm/llvm-readelf" -h -lW lib/libv8-link-test.so > "$package_work/android-link-test.txt"
  grep -E "^[[:space:]]*\[Requesting program interpreter: $interpreter\]$" \
    "$package_work/android-d8.txt"
  python3 "$root/scripts/check_android_elf.py" "$package_work/android-d8.txt" "$machine" "$page_size" --load-only
  python3 "$root/scripts/check_android_elf.py" "$package_work/android-link-test.txt" "$machine" "$page_size"
  printf 'Android %s shared-library link and %s KiB PT_LOAD/GNU_RELRO alignment passed\n' "$abi" "$((page_size / 1024))"
elif [[ "$target" == ios-* ]]; then
  link_example -o "$package_work/ios-link-test"
  test "$(xcrun lipo -archs "$package_work/ios-link-test")" = "$apple_arch"
  xcrun vtool -show-build "$package_work/ios-link-test" |
    grep -E "^[[:space:]]*platform[[:space:]]+$apple_platform$"
  printf 'iOS SDK cross-link passed for %s (%s)\n' "$apple_sdk" "$apple_arch"
else
  if [[ "$target" == macos-* ]]; then
    test "$(xcrun lipo -archs bin/d8)" = "$apple_arch"
  fi
  link_example -o bin/hello-world
  if [[ "$target" == linux-* ]]; then
    for executable in bin/d8 bin/hello-world; do
      report=$("$llvm/llvm-readelf" -h "$executable")
      grep -E "^[[:space:]]*Class:[[:space:]]+$elf_class$" <<< "$report"
      grep -E "^[[:space:]]*Machine:[[:space:]]+$machine$" <<< "$report"
    done
  fi
  if [[ "$target" == linux-arm64 ]]; then
    # The CI ARM64 runner executes this linked example alongside the extracted d8.
    install_file 755 bin/hello-world "$deliverables/hello-world-test"
  else
    "$root/scripts/smoke-test-v8.sh" "$version" "${run_binary[@]}"
  fi
fi

cd "$deliverables"
shasum -a 256 "$archive" > SHA256SUMS
mkdir -p "$root/dist"
mv -- "$archive" SHA256SUMS "$root/dist/"
if [[ "$target" == linux-arm64 ]]; then
  mv -- hello-world-test "$root/dist/"
  printf 'Prepared %s for native ARM64 verification\n' "$root/dist/$archive"
else
  printf 'Built and verified %s\n' "$root/dist/$archive"
fi

if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  printf 'version=%s\nrevision=%s\npackage=%s\n' "$version" "$v8_revision" "$package_name" \
    >> "$GITHUB_OUTPUT"
fi
