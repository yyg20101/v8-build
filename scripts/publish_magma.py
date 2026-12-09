"""Publish the verified Magma A/B pair under its own V8 version tag."""

import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import sleep

from assemble_magma_bundle import DIRECTORIES, extract_package, load_json, source_receipt, verify_bundle
from check_android_elf import check_magma_elf
from magma_config import (
    ANDROID_API, NDK_VERSION, TARGETS, validate_arm64_optimization, validate_gn, validate_release_revision,
)
from magma_provenance import TURBOLEV_PATCH, file_digest, source_patch_receipt
from v8_release import asset_digests, find_release, gh_release
from v8_version import VERSION, github


def release_tag(version, revision=""):
    cleaned = validate_release_revision(revision)
    return f"v8-{version}-magma.{cleaned}" if cleaned else f"v8-{version}-magma"


def matches_expected_patches(actual, expected):
    if not isinstance(actual, list) or len(actual) != len(expected):
        return False
    for got, want in zip(actual, expected, strict=True):
        if not isinstance(got, dict) or not (set(got) <= {"path", "sha256", "status"}):
            return False
        if got.get("path") != want["path"] or got.get("sha256") != want["sha256"]:
            return False
        if "status" in got and (got["path"] != TURBOLEV_PATCH.as_posix() or got["status"] != "fixed-upstream"):
            return False
    return True


def build_fingerprint(info):
    targets = {}
    for target in sorted(TARGETS):
        entry = info["targets"][target]
        record = {
            "pointerCompression": entry["pointerCompression"],
            "effectiveArgs": entry["effectiveArgs"],
            "sourcePatches": entry.get("sourcePatches"),
        }
        if target == "android-arm64":
            pgo = entry.get("builtinsPgo") or {}
            record |= {
                "arm64OptMode": entry.get("arm64OptMode"),
                "v8OptimizationFlag": entry.get("v8OptimizationFlag"),
                "builtinsPgo": {
                    "enabled": bool(pgo.get("enabled", False)),
                    "profile": pgo.get("profile"),
                    "sha256": pgo.get("sha256"),
                    "configSha256": pgo.get("configSha256"),
                },
            }
        targets[target] = record
    return {"sourcePatches": info.get("sourcePatches", []), "targets": targets}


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
    expected_patches = source_patch_receipt("android-arm64", "speed")
    if not published and not matches_expected_patches(info.get("sourcePatches"), expected_patches):
        raise ValueError("The Magma bundle does not record the expected V8 source patch")
    metrics = {"sourcePatches": info.get("sourcePatches", []), "targets": {}}
    for target, relative in DIRECTORIES.items():
        target_pc = enabled and target != "android-arm"
        directory = root / relative
        flags = validate_gn((directory / "args.full.txt").read_text(), target, str(int(target_pc)),
                            historical=historical)
        if flags != info["targets"][target]["effectiveArgs"]:
            raise ValueError(f"{root.name}: GN configuration differs from the receipt for {target}")
        if not published and "sourcePatches" in info["targets"][target]:
            if not matches_expected_patches(info["targets"][target]["sourcePatches"],
                                            source_patch_receipt(target, "speed")):
                raise ValueError(f"{root.name}: unexpected V8 source patches recorded for {target}")
        link = load_json(directory / "consumer-link.json")
        android = target.startswith("android-")
        mode = "android-shared-link" if android else "macos-native-js-wasm"
        if (link["status"], link["mode"], link["pointerCompression"]) != ("passed", mode, target_pc):
            raise ValueError(f"{root.name}: consumer acceptance is required for {target}")
        if not android and not published and link.get("productionTiers") != "passed":
            raise ValueError(f"{root.name}: macOS production-tiers smoke check is required")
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
        target_summary = {
            "archiveBytes": link["archiveBytes"],
            "shortBuiltinCalls": flags.get("v8_enable_short_builtin_calls"),
        }
        if android:
            target_summary |= {
                "strippedSharedObjectBytes": link.get("strippedSharedObjectBytes"),
                "sectionBytes": link.get("sectionBytes", {}),
            }
        else:
            target_summary["productionTiers"] = link.get("productionTiers")
        if target == "android-arm64":
            target_summary |= {
                "v8OptimizationFlag": arm64.get("v8OptimizationFlag"),
                "builtinsPgo": arm64.get("builtinsPgo", {}),
            }
        metrics["targets"][target] = target_summary
    arm = DIRECTORIES["android-arm"] + "/libv8_monolith.a"
    return source_receipt(info), lock["components"]["android-arm"]["files"][arm], build_fingerprint(info), metrics


def bundle_pair(bundles, version, *, published=False):
    if not re.fullmatch(VERSION, version):
        raise ValueError("Expected a resolved V8 version")
    names = {f"v8-{version}-magma-pc-{pc}.tar.gz": pc for pc in ("on", "off")}
    paths = sorted(bundles.rglob("*.tar.gz"))
    if sorted(path.name for path in paths) != sorted(names):
        raise ValueError("Publication requires exactly one full PC-on and one full PC-off bundle")

    files = {}
    identity = None
    fingerprints = {}
    summaries = {}
    for archive in paths:
        pc = names[archive.name]
        checksum = archive.with_name(archive.name.removesuffix(".tar.gz") + ".sha256")
        with TemporaryDirectory(prefix="magma-verify-") as directory:
            root = extract_package(archive, Path(directory), checksum_file=checksum)
            locked, arm_digest, fingerprint, metrics = inspect_bundle(root, version, pc, published=published)
        current = (locked, arm_digest)
        if identity is not None and current != identity:
            raise ValueError("Magma bundles must share one source lock and one ARMv7 archive")
        identity = current
        fingerprints[pc] = fingerprint
        summaries[pc] = metrics
        files.update({archive.name: archive, checksum.name: checksum})
    report = {"source": identity[0], "fingerprints": fingerprints, "summary": summaries}
    return files, {name: file_digest(path) for name, path in files.items()}, report


def _format_int(value):
    return f"{value:,}" if isinstance(value, int) else "—"


def release_notes(version, *, revision="", summary=None):
    cleaned = validate_release_revision(revision)
    version_line = f"**V8 版本** `{version}`（修订 `{cleaned}`）" if cleaned else f"**V8 版本** `{version}`"
    text = (
        f"{version_line}\n\n"
        "**支持的 ABI** Android `arm64-v8a`、`armeabi-v7a`，macOS `arm64`\n\n"
        f"**NDK/API** Android NDK `{NDK_VERSION}`，原生 API `{ANDROID_API}`\n\n"
        "## 编译配置\n\n"
        "- `magma` official 构建，提供可嵌入共享库的 `libv8_monolith.a`，启用栈零初始化并保留 unwind tables。"
        "Android 使用 NDK libc++，macOS 使用系统 libc++。\n"
        "- PC-on 开启 Android `arm64-v8a` 和 macOS `arm64` 的指针压缩、短内建调用和 external code space，PC-off 关闭。"
        "两套产物的 Android `armeabi-v7a` 均关闭指针压缩。\n"
        "- 保留 Sparkplug、Maglev、TurboFan 和 WebAssembly，关闭 V8 Sandbox、ThinLTO、ICU、Temporal 和 Rust。\n"
        "- Android 消费链接页对齐为 `arm64-v8a` 16 KiB、`armeabi-v7a` 4 KiB。\n"
    )
    if not summary:
        return text

    pgo_parts = []
    for pc in ("on", "off"):
        pgo = summary.get(pc, {}).get("targets", {}).get("android-arm64", {}).get("builtinsPgo", {})
        status = pgo.get("status", "unknown")
        reordered = pgo.get("reorderedBuiltins")
        detail = f"`{status}`（重排 {reordered} 个 builtins）" if pgo.get("enabled") and reordered else f"`{status}`"
        pgo_parts.append(f"PC-{pc} {detail}")
    patches = summary.get("on", {}).get("sourcePatches") or summary.get("off", {}).get("sourcePatches") or []
    patch_text = "、".join(
        f"`{entry['path']}`（`{entry['sha256'][:12]}`"
        + (f"，{entry['status']}" if "status" in entry else "")
        + "）"
        for entry in patches
    ) or "无"
    lines = [
        "",
        "## 产物指纹与验证摘要",
        "",
        f"- **Android ARM64 Builtins PGO**：{'；'.join(pgo_parts)}",
        f"- **源码补丁**：{patch_text}",
    ]
    mac_tiers = [summary.get(pc, {}).get("targets", {}).get("macos-arm64", {}).get("productionTiers")
                 for pc in ("on", "off")]
    if all(status == "passed" for status in mac_tiers):
        lines.append("- **macOS 原生验证**：确定性模式与生产分层模式（`--wasm-lazy-compilation --wasm-fast-api` / Maglev / Liftoff）均通过")
    lines.extend([
        "",
        "| 配置 | 目标 | 剥离后 `.so` (bytes) | `.text` | `.rodata` | `.eh_frame` / `.ARM.exidx` |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ])
    for pc in ("on", "off"):
        targets = summary.get(pc, {}).get("targets", {})
        for target in ("android-arm64", "android-arm"):
            entry = targets.get(target)
            if not entry:
                continue
            sections = entry.get("sectionBytes", {})
            unwind = sections.get(".eh_frame") if target == "android-arm64" else sections.get(".ARM.exidx")
            lines.append(
                f"| PC-{pc} | `{target}` | {_format_int(entry.get('strippedSharedObjectBytes'))} | "
                f"{_format_int(sections.get('.text'))} | {_format_int(sections.get('.rodata'))} | "
                f"{_format_int(unwind)} |"
            )
    return text + "\n".join(lines) + "\n"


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


def publish(repository, version, bundles, commit, revision=""):
    cleaned = validate_release_revision(revision)
    assets, digests, current = bundle_pair(bundles, version)
    tag = release_tag(version, cleaned)
    notes = release_notes(version, revision=cleaned, summary=current["summary"])
    title = f"Magma V8 {version} (rev {cleaned})" if cleaned else f"Magma V8 {version}"
    release = find_release(repository, tag)
    if release and release["prerelease"]:
        raise ValueError(f"Unexpected prerelease at {tag}")
    uploaded = asset_digests(release)
    existing = {asset["name"] for asset in (release or {}).get("assets", [])}

    with TemporaryDirectory(prefix="magma-release-") as directory:
        scratch = Path(directory)
        if digests.keys() <= uploaded.keys() and not digests.items() <= uploaded.items():
            # A fresh build can produce different archive bytes for the same SDK configuration.
            downloaded = scratch / "existing"
            downloaded.mkdir()
            patterns = [arg for name in assets for arg in ("--pattern", name)]
            gh_release(repository, "download", tag, "--dir", str(downloaded), *patterns)
            _, previous, previous_report = bundle_pair(downloaded, version, published=not release["draft"])
            if previous_report["source"] != current["source"] or not previous.items() <= uploaded.items():
                raise ValueError(f"Existing Magma release assets do not match the source lock for {tag}")
            if previous_report["fingerprints"] != current["fingerprints"]:
                next_rev = str(int(cleaned) + 1) if cleaned else "2"
                raise ValueError(
                    f"Existing Magma release assets at {tag} were built with a different configuration, "
                    f"PGO profile, or source patches; set release_revision={next_rev} "
                    f"(tag v8-{version}-magma.{next_rev}) to publish the updated build"
                )
            digests = previous
            notes = release_notes(version, revision=cleaned, summary=previous_report["summary"])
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
                       "--target", commit, "--latest=false", "--title", title,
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
    publish(
        os.environ["GITHUB_REPOSITORY"],
        version,
        Path(directory),
        os.environ["GITHUB_SHA"],
        revision=os.environ.get("RELEASE_REVISION", ""),
    )
