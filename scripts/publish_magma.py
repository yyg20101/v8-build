"""Publish the verified Magma A/B pair under its own V8 version tag."""

import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import sleep

from assemble_magma_bundle import DIRECTORIES, extract_package, load_json, source_receipt, verify_bundle
from check_android_elf import check_magma_elf
from magma_config import ANDROID_API, NDK_VERSION, TARGETS, validate_arm64_optimization, validate_gn
from magma_provenance import file_digest, source_patch_receipt
from v8_release import asset_digests, find_release, gh_release
from v8_version import VERSION, github


def inspect_bundle(root, version, pc, *, published=False):
    verify_bundle(root)
    info = load_json(root / "BUILD_INFO.json")
    lock = load_json(root / "prebuilts.lock.json")
    enabled = pc == "on"
    if (info["sourceTag"], info["profile"], info["pointerCompression"]) != (version, "magma", enabled):
        raise ValueError(f"Unexpected version or pointer compression in {root.name}")
    if (set(info["abis"]) != set(TARGETS.values()) or set(info["targets"]) != set(TARGETS)
            or set(lock["components"]) != {*TARGETS, "android-include", "macos-include"}):
        raise ValueError(f"{root.name}: publication requires all Magma ABIs")
    arm64 = info["targets"]["android-arm64"]
    if arm64.get("builtinsPgo", {}).get("requested", "auto") != "auto":
        raise ValueError("The Magma release requires the standard builtins PGO selection")
    historical = published and "arm64OptMode" not in arm64
    if not historical and arm64.get("arm64OptMode") != "speed":
        raise ValueError("The Magma release requires the standard Android ARM64 speed bundle")
    if not published and info.get("sourcePatches") != source_patch_receipt():
        raise ValueError("The Magma bundle does not record the expected V8 source patch")
    for target, relative in DIRECTORIES.items():
        target_pc = enabled and target != "android-arm"
        directory = root / relative
        flags = validate_gn((directory / "args.full.txt").read_text(), target, str(int(target_pc)),
                            historical=historical)
        if flags != info["targets"][target]["effectiveArgs"]:
            raise ValueError(f"{root.name}: GN configuration differs from the receipt for {target}")
        link = load_json(directory / "consumer-link.json")
        android = target.startswith("android-")
        mode = "android-shared-link" if android else "macos-native-js-wasm"
        if (link["status"], link["mode"], link["pointerCompression"]) != ("passed", mode, target_pc):
            raise ValueError(f"{root.name}: consumer acceptance is required for {target}")
        if android and (link["ndkVersion"], link["androidApi"], link["pageSize"]) != (
            NDK_VERSION, ANDROID_API, 16384 if target == "android-arm64" else 4096,
        ):
            raise ValueError(f"{root.name}: unexpected NDK, API or alignment for {target}")
        if android and not historical:
            machine = "AArch64" if target == "android-arm64" else "ARM"
            verified = check_magma_elf((directory / "consumer-link-elf.txt").read_text(), machine)
            if any(link.get(key) != value for key, value in verified.items()):
                raise ValueError(f"{root.name}: ELF report differs from the receipt for {target}")
        if target == "android-arm64" and not published:
            flag = validate_arm64_optimization(link.get("v8OptimizationFlag", ""), "speed")
            if arm64.get("v8OptimizationFlag") != flag:
                raise ValueError(f"{root.name}: V8 core optimization differs from the receipt")
    arm = DIRECTORIES["android-arm"] + "/libv8_monolith.a"
    return source_receipt(info), lock["components"]["android-arm"]["files"][arm]


def bundle_pair(bundles, version, *, published=False):
    if not re.fullmatch(VERSION, version):
        raise ValueError("Expected a resolved V8 version")
    names = {f"v8-{version}-magma-pc-{pc}.tar.gz": pc for pc in ("on", "off")}
    paths = sorted(bundles.rglob("*.tar.gz"))
    if sorted(path.name for path in paths) != sorted(names):
        raise ValueError("Publication requires exactly one full PC-on and one full PC-off bundle")

    files = {}
    identity = None
    for archive in paths:
        checksum = archive.with_name(archive.name.removesuffix(".tar.gz") + ".sha256")
        with TemporaryDirectory(prefix="magma-verify-") as directory:
            root = extract_package(archive, Path(directory), checksum_file=checksum)
            current = inspect_bundle(root, version, names[archive.name], published=published)
        if identity is not None and current != identity:
            raise ValueError("Magma bundles must share one source lock and one ARMv7 archive")
        identity = current
        files.update({archive.name: archive, checksum.name: checksum})
    return files, {name: file_digest(path) for name, path in files.items()}, identity[0]


def release_notes(version):
    return (
        f"**V8 版本** `{version}`\n\n"
        "**支持的 ABI** Android `arm64-v8a`、`armeabi-v7a`，macOS `arm64`\n\n"
        f"**NDK/API** Android NDK `{NDK_VERSION}`，原生 API `{ANDROID_API}`\n\n"
        "## 编译配置\n\n"
        "- `magma` official 构建，提供可嵌入共享库的 `libv8_monolith.a`，启用栈零初始化并保留 unwind tables。"
        "Android 使用 NDK libc++，macOS 使用系统 libc++。\n"
        "- PC-on 开启 Android `arm64-v8a` 和 macOS `arm64` 的指针压缩，PC-off 关闭。"
        "两套产物的 Android `armeabi-v7a` 均关闭指针压缩。\n"
        "- 保留 Sparkplug、Maglev、TurboFan 和 WebAssembly，关闭 V8 Sandbox、ThinLTO、ICU、Temporal 和 Rust。\n"
        "- Android 消费链接页对齐为 `arm64-v8a` 16 KiB、`armeabi-v7a` 4 KiB。\n"
    )


def wait_for_assets(repository, tag, digests, *, published_notes=None):
    for delay in (0, 1, 2, 4, 8, 16):
        if delay:
            sleep(delay)
        release = find_release(repository, tag)
        if release and not release["prerelease"] and digests.items() <= asset_digests(release).items():
            if published_notes is None or (
                not release["draft"] and (release["body"] or "").strip() == published_notes.strip()
            ):
                return release
    raise ValueError(f"GitHub did not verify the Magma release at {tag}")


def check_existing_tag(repository, tag, commit):
    path = f"repos/{repository}/git"
    refs = github(f"{path}/matching-refs/tags/{tag}")
    for ref in refs:
        if ref["ref"] != f"refs/tags/{tag}":
            continue
        target = ref["object"]
        while target["type"] == "tag":
            target = github(f"{path}/tags/{target['sha']}")["object"]
        if (target["type"], target["sha"]) != ("commit", commit):
            raise ValueError(f"Existing tag {tag} does not point to the build commit {commit}")


def publish(repository, version, bundles, commit):
    assets, digests, source = bundle_pair(bundles, version)
    tag = f"v8-{version}-magma"
    notes = release_notes(version)
    release = find_release(repository, tag)
    if release and release["prerelease"]:
        raise ValueError(f"Unexpected prerelease at {tag}")
    uploaded = asset_digests(release)
    existing = {asset["name"] for asset in (release or {}).get("assets", [])}

    with TemporaryDirectory(prefix="magma-release-") as directory:
        scratch = Path(directory)
        if digests.keys() <= uploaded.keys() and not digests.items() <= uploaded.items():
            # A fresh build can produce different archive bytes for the same SDK version.
            downloaded = scratch / "existing"
            downloaded.mkdir()
            patterns = [arg for name in assets for arg in ("--pattern", name)]
            gh_release(repository, "download", tag, "--dir", str(downloaded), *patterns)
            _, previous, previous_source = bundle_pair(downloaded, version, published=not release["draft"])
            if previous_source != source or not previous.items() <= uploaded.items():
                raise ValueError(f"Existing Magma release assets do not match the source lock for {tag}")
            digests = previous
        elif any(uploaded.get(name) != digests[name] for name in existing & digests.keys()):
            raise ValueError(f"A Magma release asset at {tag} has different contents")

        if release and not release["draft"] and digests.items() <= uploaded.items() and (
            (release["body"] or "").strip() == notes.strip()
        ):
            print(f"Reusing verified Magma release at {release['html_url']}")
            return

        notes_file = scratch / "notes.md"
        notes_file.write_text(notes, encoding="utf-8")
        if release is None:
            check_existing_tag(repository, tag, commit)
            gh_release(repository, "create", tag, *(str(path) for path in assets.values()),
                       "--target", commit, "--latest=false", "--title", f"Magma V8 {version}",
                       "--notes-file", str(notes_file), "--draft")
        else:
            missing = [str(path) for name, path in assets.items() if name not in existing]
            if missing:
                gh_release(repository, "upload", tag, *missing)
        staged = wait_for_assets(repository, tag, digests)
        if staged["draft"] or (staged["body"] or "").strip() != notes.strip():
            gh_release(repository, "edit", tag, "--draft=false", "--latest=false", "--notes-file", str(notes_file))
        release = wait_for_assets(repository, tag, digests, published_notes=notes)
        print(f"Verified Magma release at {release['html_url']}")


if __name__ == "__main__":
    version, directory = sys.argv[1:]
    publish(os.environ["GITHUB_REPOSITORY"], version, Path(directory), os.environ["GITHUB_SHA"])
