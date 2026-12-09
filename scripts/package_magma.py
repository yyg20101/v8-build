"""Package and test a single Magma V8 target."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from check_android_elf import MAGMA_EXPORT, check_magma_elf
from magma_archive import write_tar_gz
from magma_builtins_pgo import PGO_MODES
from magma_config import (
    ANDROID_API, ARM64_OPT_MODES, DEPOT_REPOSITORY, NDK_VERSION, ROOT, TARGETS, V8_REPOSITORY, validate_gn,
    validate_arm64_optimization, validate_pgo_gn,
)
from magma_provenance import file_digest, output, source_patch_receipt, trace_archive, verify_source_patch, write_json
from v8_version import Version


def native_archive(path, destination, ar):
    with path.open("rb") as stream:
        thin = stream.read(8) == b"!<thin>\n"
    if thin:
        subprocess.run(
            [ar, "-M"], cwd=path.parents[1], text=True, check=True,
            input=f'CREATE "{destination}"\nADDLIB "obj/{path.name}"\nSAVE\nEND\n',
        )
    else:
        shutil.copyfile(path, destination)


def ndk_tools():
    sdk = Path(os.environ.get("ANDROID_HOME", ""))
    location = os.environ.get("V8_MAGMA_ANDROID_NDK") or os.environ.get("ANDROID_NDK_HOME")
    ndk = Path(location or sdk / "ndk" / NDK_VERSION).resolve()
    properties = (ndk / "source.properties").read_text()
    if not re.search(rf"^Pkg\.Revision\s*=\s*{re.escape(NDK_VERSION)}\s*$", properties, re.MULTILINE):
        raise ValueError(f"Magma requires Android NDK {NDK_VERSION}: {ndk}")
    host = {"Darwin": "darwin-x86_64", "Linux": "linux-x86_64"}[platform.system()]
    return ndk / "toolchains/llvm/prebuilt" / host / "bin"


def smoke_test(package, target, scratch, pointer_compression):
    common = [
        "-std=c++20", "-fno-exceptions", "-fno-rtti", "-stdlib=libc++", "-DV8_GN_HEADER", "-fPIC",
        f"-DV8_POINTER_COMPRESSION={int(pointer_compression)}",
        "-Iinclude", str(ROOT / "examples/magma-v8-smoke.cc"), "lib/libv8_monolith.a",
    ]
    if target.startswith("android-"):
        ndk = ndk_tools()
        arm64 = target == "android-arm64"
        triple = "aarch64-linux-android" if arm64 else "armv7a-linux-androideabi"
        compiler = ndk / f"{triple}{ANDROID_API}-clang++"
        page_size = 16384 if arm64 else 4096
        binary = scratch / "libmagma-v8-probe.so"
        export_map = "magma-v8-smoke.map"
        (scratch / export_map).write_text(f"{{ global: {MAGMA_EXPORT}; local: *; }};\n", encoding="utf-8")
        options = [
            "-shared", "-fvisibility=hidden", "-Wl,--gc-sections", "-Wl,--icf=safe", "-Wl,--exclude-libs,ALL",
            f"-Wl,--version-script=../{export_map}",
            "-Wl,--no-undefined", "-Wl,-z,relro", f"-Wl,-z,max-page-size={page_size}",
            f"-Wl,-z,common-page-size={page_size}",
        ]
        if not arm64:
            options += ["-march=armv7-a", "-mfloat-abi=softfp", "-mfpu=neon"]
        subprocess.run([compiler, *options, *common, "-pthread", "-ldl", "-llog", "-landroid",
                        "-lm", "-latomic", "-o", binary], cwd=package, check=True)
        subprocess.run([ndk / "llvm-strip", "--strip-unneeded", binary], check=True)
        elf = output(ndk / "llvm-readelf", "-h", "-lW", "-dW", "-SW", "--dyn-syms", binary)
        if "Shared library: [libc++_shared.so]" not in elf:
            raise ValueError("The Android smoke test did not link the NDK shared libc++")
        (package / "consumer-link-elf.txt").write_text(elf + "\n", encoding="utf-8")
        return {
            **check_magma_elf(elf, "AArch64" if arm64 else "ARM"),
            "status": "passed", "mode": "android-shared-link", "androidApi": ANDROID_API,
            "ndkVersion": NDK_VERSION, "consumerClang": output(compiler, "--version"),
            "strippedSharedObjectBytes": binary.stat().st_size, "strippedSharedObjectSha256": file_digest(binary),
            "linkerFlags": options,
        }

    binary = scratch / "magma-v8-probe"
    compiler = output("xcrun", "--sdk", "macosx", "--find", "clang++")
    sdk = output("xcrun", "--sdk", "macosx", "--show-sdk-path")
    subprocess.run(
        [compiler, "-arch", "arm64", "-isysroot", sdk, "-DMAGMA_V8_SMOKE_MAIN", "-Wl,-dead_strip",
         *common, "-framework", "CoreFoundation", "-framework", "Foundation",
         "-framework", "Security", "-o", binary],
        cwd=package, check=True,
    )
    if output("xcrun", "lipo", "-archs", binary) != "arm64":
        raise ValueError("The macOS smoke test is not a native arm64 executable")
    subprocess.run([binary], check=True, timeout=60)
    subprocess.run([binary, "--production-tiers"], check=True, timeout=60)
    return {
        "status": "passed", "mode": "macos-native-js-wasm", "productionTiers": "passed",
        "consumerClang": output(compiler, "--version"),
        "appleSdk": output("xcrun", "--sdk", "macosx", "--show-sdk-version"),
    }


def package_target(work, target, version, pointer_compression, arm64_opt_mode="speed", builtins_pgo="auto"):
    source = work / "v8"
    build = source / f"out/{target}"
    gn = source / f"buildtools/{'linux64' if target.startswith('android-') else 'mac'}/gn"
    ninja = source / "third_party/ninja/ninja"
    llvm = source / "third_party/llvm-build/Release+Asserts/bin"
    if output("git", "rev-parse", "HEAD", cwd=source) != version.revision or (
        output("git", "rev-parse", "HEAD", cwd=work / "depot_tools") != version.depot_tools
    ):
        raise ValueError("The V8 checkout or depot_tools does not match the source lock")
    verify_source_patch(source, target, arm64_opt_mode)
    enabled = pointer_compression == "1" and target != "android-arm"
    name = f"v8-{version.version}-magma-{target}-pc-{'on' if enabled else 'off'}"
    if arm64_opt_mode == "size":
        name += "-size"
    if builtins_pgo == "off":
        name += "-pgo-off"
    variant = {}
    if target == "android-arm64":
        opt_flag = validate_arm64_optimization((build / "args.core-cflags.txt").read_text(), arm64_opt_mode)
        variant = {"arm64OptMode": arm64_opt_mode, "v8OptimizationFlag": opt_flag}
    with TemporaryDirectory(prefix="package-magma-", dir=work) as temporary:
        scratch = Path(temporary)
        package = scratch / name
        (package / "lib").mkdir(parents=True)
        archive = package / "lib/libv8_monolith.a"
        native_archive(build / "obj/libv8_monolith.a", archive, llvm / "llvm-ar")
        shutil.copytree(source / "include", package / "include")
        shutil.copyfile(source / f"out/sdk-{target}/gen/include/v8-gn.h", package / "include/v8-gn.h")
        for filename in ("args.gn", "args.full.txt", "dependency-revisions.txt"):
            shutil.copyfile(build / filename, package / filename)
        listing = (package / "args.full.txt").read_text()
        effective = validate_gn(listing, target, pointer_compression, arm64_opt_mode)
        if target == "android-arm64":
            receipt_path = build / "builtins-pgo.json"
            if receipt_path.is_file():
                pgo = json.loads(receipt_path.read_text(encoding="utf-8"))
            else:
                pgo = {"requested": builtins_pgo, "status": "previously-built-without-profile", "enabled": False}
            if pgo["requested"] != builtins_pgo:
                raise ValueError("Builtins PGO mode does not match the compiled workspace")
            validate_pgo_gn(listing, pgo)
            variant["builtinsPgo"] = pgo
        subprocess.run(
            [sys.executable, ROOT / "scripts/package-runtime.py", build, scratch / "link.txt", llvm / "llvm-ar",
             package / "lib/libv8_runtime.a", scratch / "driver-flags.txt", target, "--system-runtime"], check=True,
        )
        members, third_party = trace_archive(source, build, package, archive, llvm / "llvm-ar")
        link = smoke_test(package, target, scratch, enabled)
        link.update({"archiveBytes": archive.stat().st_size, "archiveMembers": members,
                     "linkedThirdPartyCount": third_party, "pointerCompression": enabled, **variant})
        write_json(package / "consumer-link.json", link)
        notes = [
            "The deprecated GN argument use_custom_libcxx is explicitly disabled for this SDK.",
            "The selected builtins PGO setting and its upstream compatibility are recorded in args.gn.",
        ]
        if target.startswith("android-"):
            notes.append("Chromium resource allowlist generation is disabled so official builds can strip debug information.")
        write_json(package / "BUILD_INFO.json", {
            "profile": "magma", "target": target, "abis": [TARGETS[target]], "pointerCompression": enabled,
            "sourceTag": version.version, "sourceRevision": version.revision, "sourceRepository": V8_REPOSITORY,
            "sourceFetchRepository": V8_REPOSITORY, "depotToolsRepository": DEPOT_REPOSITORY,
            "depotToolsRevision": version.depot_tools, "depsSha256": file_digest(source / "DEPS"),
            "sourcePatches": source_patch_receipt(target, arm64_opt_mode, source=source),
            "clang": output(llvm / "clang++", "--version"), "gn": output(gn, "--version"),
            "ninja": output(ninja, "--version"), "effectiveArgs": effective,
            "compatibilityNotes": notes, **variant,
        })
        dist = ROOT / "dist"
        dist.mkdir(exist_ok=True)
        tarball = scratch / f"{name}.tar.gz"
        write_tar_gz(package, tarball, name)
        checksum = file_digest(tarball)
        shutil.move(tarball, dist / tarball.name)
        (dist / "SHA256SUMS").write_text(f"{checksum}  {tarball.name}\n", encoding="utf-8")
    print(f"Verified {name}: {link}", flush=True)
    if target.startswith("android-") and (summary := os.environ.get("GITHUB_STEP_SUMMARY")):
        sections = link["sectionBytes"]
        with Path(summary).open("a", encoding="utf-8") as stream:
            print(f"### {name}\n", file=stream)
            if target == "android-arm64":
                print(f"V8 core optimization {link['v8OptimizationFlag']}\n", file=stream)
                pgo = link["builtinsPgo"]
                print(f"ARM64 builtins PGO {pgo['requested']} · {pgo['status']}\n", file=stream)
            print("| Stripped .so (bytes) | .text | .rodata | .eh_frame | .ARM.exidx |", file=stream)
            print("| ---: | ---: | ---: | ---: | ---: |", file=stream)
            print(f"| {link['strippedSharedObjectBytes']} | {sections['.text']} | {sections['.rodata']} | "
                  f"{sections.get('.eh_frame', '—')} | {sections.get('.ARM.exidx', '—')} |", file=stream)
    if github_output := os.environ.get("GITHUB_OUTPUT"):
        with Path(github_output).open("a") as stream:
            print(f"package={name}", file=stream)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("target", choices=TARGETS)
    parser.add_argument("lock", type=Path)
    parser.add_argument("pointer_compression", choices=("0", "1"))
    parser.add_argument("--arm64-opt-mode", choices=ARM64_OPT_MODES, default="speed")
    parser.add_argument("--builtins-pgo", choices=PGO_MODES, default="auto")
    args = parser.parse_args()
    package_target(args.work.resolve(), args.target, Version.from_lock(args.lock.read_text().strip()),
                   args.pointer_compression, args.arm64_opt_mode, args.builtins_pgo)
