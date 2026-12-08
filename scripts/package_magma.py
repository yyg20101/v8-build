"""Package and test a single Magma V8 target."""

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

from check_android_elf import check_elf
from magma_config import ANDROID_API, DEPOT_REPOSITORY, NDK_VERSION, ROOT, TARGETS, V8_REPOSITORY, validate_gn
from magma_provenance import file_digest, output, trace_archive, write_json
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
    return ndk / "toolchains/llvm/prebuilt/linux-x86_64/bin"


def smoke_test(package, target, scratch):
    common = [
        "-std=c++20", "-fno-exceptions", "-fno-rtti", "-stdlib=libc++", "-DV8_GN_HEADER", "-fPIC",
        "-Iinclude", str(ROOT / "examples/magma-v8-smoke.cc"), "lib/libv8_monolith.a",
    ]
    if target.startswith("android-"):
        ndk = ndk_tools()
        arm64 = target == "android-arm64"
        triple = "aarch64-linux-android" if arm64 else "armv7a-linux-androideabi"
        compiler = ndk / f"{triple}{ANDROID_API}-clang++"
        page_size = 16384 if arm64 else 4096
        binary = scratch / "libmagma-v8-probe.so"
        options = [
            "-shared", "-Wl,--gc-sections", "-Wl,--icf=safe", "-Wl,--exclude-libs,ALL",
            "-Wl,--no-undefined", "-Wl,-z,relro", f"-Wl,-z,max-page-size={page_size}",
            f"-Wl,-z,common-page-size={page_size}",
        ]
        if not arm64:
            options += ["-march=armv7-a", "-mfloat-abi=softfp", "-mfpu=neon"]
        subprocess.run([compiler, *options, *common, "-pthread", "-ldl", "-llog", "-landroid",
                        "-lm", "-latomic", "-o", binary], cwd=package, check=True)
        subprocess.run([ndk / "llvm-strip", "--strip-unneeded", binary], check=True)
        elf = output(ndk / "llvm-readelf", "-h", "-lW", "-dW", "--dyn-syms", binary)
        if not re.search(r"\bGLOBAL\s+DEFAULT\s+\d+\s+magma_v8_smoke\b", elf):
            raise ValueError("The Android shared library did not retain the exported V8 smoke test")
        if "Shared library: [libc++_shared.so]" not in elf:
            raise ValueError("The Android smoke test did not link the NDK shared libc++")
        (package / "consumer-link-elf.txt").write_text(elf + "\n", encoding="utf-8")
        return {
            **check_elf(elf, "AArch64" if arm64 else "ARM", page_size),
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
    subprocess.run([binary], check=True)
    return {
        "status": "passed", "mode": "macos-native-js-wasm", "consumerClang": output(compiler, "--version"),
        "appleSdk": output("xcrun", "--sdk", "macosx", "--show-sdk-version"),
    }


def package_target(work, target, version, pointer_compression):
    source = work / "v8"
    build = source / f"out/{target}"
    gn = source / f"buildtools/{'linux64' if target.startswith('android-') else 'mac'}/gn"
    ninja = source / "third_party/ninja/ninja"
    llvm = source / "third_party/llvm-build/Release+Asserts/bin"
    if output("git", "rev-parse", "HEAD", cwd=source) != version.revision or (
        output("git", "rev-parse", "HEAD", cwd=work / "depot_tools") != version.depot_tools
    ):
        raise ValueError("The V8 checkout or depot_tools does not match the source lock")
    enabled = pointer_compression == "1" and target != "android-arm"
    name = f"v8-{version.version}-magma-{target}-pc-{'on' if enabled else 'off'}"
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
        effective = validate_gn((package / "args.full.txt").read_text(), target, pointer_compression)
        subprocess.run(
            [sys.executable, ROOT / "scripts/package-runtime.py", build, scratch / "link.txt", llvm / "llvm-ar",
             package / "lib/libv8_runtime.a", scratch / "driver-flags.txt", target, "--system-runtime"], check=True,
        )
        members, third_party = trace_archive(source, build, package, archive, llvm / "llvm-ar")
        link = smoke_test(package, target, scratch)
        link.update({"archiveBytes": archive.stat().st_size, "archiveMembers": members,
                     "linkedThirdPartyCount": third_party, "pointerCompression": enabled})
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
            "clang": output(llvm / "clang++", "--version"), "gn": output(gn, "--version"),
            "ninja": output(ninja, "--version"), "effectiveArgs": effective,
            "compatibilityNotes": notes,
        })
        dist = ROOT / "dist"
        dist.mkdir(exist_ok=True)
        tarball = scratch / f"{name}.tar.gz"
        with tarfile.open(tarball, "w:gz", compresslevel=6) as bundle:
            bundle.add(package, arcname=name)
        checksum = file_digest(tarball)
        shutil.move(tarball, dist / tarball.name)
        (dist / "SHA256SUMS").write_text(f"{checksum}  {tarball.name}\n", encoding="utf-8")
    print(f"Verified {name}: {link}", flush=True)
    if github_output := os.environ.get("GITHUB_OUTPUT"):
        with Path(github_output).open("a") as stream:
            print(f"package={name}", file=stream)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("target", choices=TARGETS)
    parser.add_argument("lock", type=Path)
    parser.add_argument("pointer_compression", choices=("0", "1"))
    args = parser.parse_args()
    package_target(args.work.resolve(), args.target, Version.from_lock(args.lock.read_text().strip()),
                   args.pointer_compression)
