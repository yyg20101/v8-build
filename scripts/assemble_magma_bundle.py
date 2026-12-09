"""Assemble and validate an official-source bundle for Magma."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
from tempfile import TemporaryDirectory

from magma_archive import write_tar_gz
from magma_builtins_pgo import PGO_MODES
from magma_config import ARM64_OPT_MODES, DEPOT_REPOSITORY, TARGETS, V8_REPOSITORY
from magma_provenance import ANDROID_ARM64_SIZE_PATCH, file_digest, write_json
from v8_version import VERSION


SOURCE_FIELDS = (
    "sourceTag", "sourceRevision", "sourceRepository", "sourceFetchRepository",
    "depotToolsRepository", "depotToolsRevision", "depsSha256",
)
DIRECTORIES = {target: f"{target.split('-')[0]}/{abi}" for target, abi in TARGETS.items()}
NOTICE = Path("notice-assets/magma-notices/magma-engine-native/v8")


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def files_under(root):
    return sorted(path for path in root.rglob("*") if path.is_file())


def hashes(root, paths):
    return {path.relative_to(root).as_posix(): file_digest(path) for path in sorted(paths)}


def header_tree(root):
    files = sorted((path for path in files_under(root) if path != root / ".version"),
                   key=lambda path: path.relative_to(root).as_posix())
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + bytes.fromhex(file_digest(path)))
    return {"count": len(files), "sha256": digest.hexdigest()}


def bundle_path(root, relative):
    name = Path(relative)
    path = root / name
    if name.is_absolute() or ".." in name.parts or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Path is outside the bundle: {relative}")
    return path


def verify_file(root, relative, expected):
    path = bundle_path(root, relative)
    if not path.is_file() or file_digest(path) != expected:
        raise ValueError(f"Missing file or SHA-256 mismatch: {relative}")
    return path


def source_receipt(data):
    receipt = {field: data[field] for field in SOURCE_FIELDS}
    if (receipt["sourceRepository"], receipt["sourceFetchRepository"], receipt["depotToolsRepository"]) != (
        V8_REPOSITORY, V8_REPOSITORY, DEPOT_REPOSITORY,
    ):
        raise ValueError("Magma requires the official V8 and depot_tools repositories")
    if not re.fullmatch(VERSION, receipt["sourceTag"]):
        raise ValueError("Invalid official V8 source tag")
    for name, width in (("sourceRevision", 40), ("depotToolsRevision", 40), ("depsSha256", 64)):
        if not re.fullmatch(rf"[0-9a-f]{{{width}}}", receipt[name]):
            raise ValueError(f"Invalid {name} in V8 source receipt")
    return receipt


def package_licenses(package, link):
    inventory = load_json(package / "linked-third-party-licenses.json")
    if "licenses/LICENSE" not in inventory["v8"]:
        raise ValueError("Missing the original V8 LICENSE")
    if len(inventory["components"]) != link["linkedThirdPartyCount"]:
        raise ValueError("Linked component count differs from the license inventory")
    by_path = dict(inventory["v8"])
    for name, component in inventory["components"].items():
        if not component["inputs"] or not component["licenseFiles"]:
            raise ValueError(f"Linked third-party component {name} has no input or LICENSE/NOTICE")
        for relative, digest in component["licenseFiles"].items():
            if relative in by_path and by_path[relative] != digest:
                raise ValueError(f"Conflicting license digests for {relative}")
            by_path[relative] = digest
    for relative, expected in by_path.items():
        if not Path(relative).is_relative_to("licenses"):
            raise ValueError(f"Unexpected license path: {relative}")
        verify_file(package, relative, expected)
    if by_path != hashes(package, files_under(package / "licenses")):
        raise ValueError("The imported package has licenses missing from its link inventory")
    return by_path


def extract_package(archive, directory, *, checksum_file=None):
    checksum = (checksum_file or archive.parent / "SHA256SUMS").read_text().splitlines()
    if checksum != [f"{file_digest(archive)}  {archive.name}"]:
        raise ValueError(f"Archive SHA-256 did not match: {archive}")
    name = archive.name.removesuffix(".tar.gz")
    with tarfile.open(archive, "r:gz") as stream:
        members = stream.getmembers()
        for member in members:
            if not Path(member.name).is_relative_to(name) or not (member.isfile() or member.isdir()):
                raise ValueError(f"Invalid member in {archive.name}: {member.name}")
        stream.extractall(directory, filter="data")
    return directory / name


def assemble(packages, destination, pc, requested=None, arm64_opt_mode="speed", builtins_pgo="auto"):
    destination.mkdir()
    metadata, components, platforms, revisions, metrics = {}, {}, {}, [], {}
    receipt, shared_patches, patches_by_path = None, None, {}
    size_patch = ANDROID_ARM64_SIZE_PATCH.as_posix()
    for package in packages:
        info = load_json(package / "BUILD_INFO.json")
        target = info["target"]
        enabled = pc == "on" and target != "android-arm"
        if target not in TARGETS or target in components or (
            info["profile"], info["pointerCompression"], info["abis"]
        ) != ("magma", enabled, [TARGETS[target]]):
            raise ValueError(f"Unexpected target or pointer compression in {package.name}")
        locked = source_receipt(info)
        if receipt is not None and receipt != locked:
            raise ValueError("All Magma targets must use one V8 source and DEPS lock")
        current_patches = info.get("sourcePatches", [])
        if any(entry["path"] == size_patch for entry in current_patches) and (
            target != "android-arm64" or arm64_opt_mode != "size"
        ):
            raise ValueError(f"{target}: unexpected Android ARM64 size patch in {arm64_opt_mode} bundle")
        common_patches = [entry for entry in current_patches if entry["path"] != size_patch]
        if shared_patches is not None and shared_patches != common_patches:
            raise ValueError("All Magma targets must use the same shared V8 source patches")
        shared_patches = common_patches
        for entry in current_patches:
            previous = patches_by_path.get(entry["path"])
            if previous is not None and previous != entry:
                raise ValueError(f"Conflicting V8 source patch {entry['path']} across targets")
            patches_by_path[entry["path"]] = entry
        receipt = locked
        link = load_json(package / "consumer-link.json")
        library = package / "lib/libv8_monolith.a"
        if (link["status"], link["pointerCompression"], link["archiveBytes"]) != (
            "passed", enabled, library.stat().st_size,
        ):
            raise ValueError(f"{target}: invalid consumer verification receipt")
        if target == "android-arm64" and (
            info.get("arm64OptMode", "speed"), link.get("arm64OptMode", "speed")
        ) != (arm64_opt_mode, arm64_opt_mode):
            raise ValueError("Android ARM64 package does not match the requested optimization mode")
        if target == "android-arm64":
            pgo = info.get("builtinsPgo", {})
            if pgo.get("requested", "auto") != builtins_pgo or link.get("builtinsPgo", {}) != pgo:
                raise ValueError("Android ARM64 package does not match the requested builtins PGO mode")
        metrics[target] = link
        for relative, expected in package_licenses(package, link).items():
            notice = destination / NOTICE / Path(relative).relative_to("licenses")
            if notice.exists() and file_digest(notice) != expected:
                raise ValueError(f"License text differs across targets: {relative}")
            notice.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(package / relative, notice)

        platform_name = target.split("-")[0]
        library_dir = destination / DIRECTORIES[target]
        (library_dir / "include").mkdir(parents=True)
        shutil.copyfile(library, library_dir / library.name)
        for name in ("args.gn", "args.full.txt", "linked-inputs.txt", "consumer-link.json"):
            shutil.copyfile(package / name, library_dir / name)
        inventory = load_json(package / "linked-third-party-licenses.json")
        for row, key in [(inventory, "v8"), *((value, "licenseFiles") for value in inventory["components"].values())]:
            row[key] = {(NOTICE / Path(name).relative_to("licenses")).as_posix(): digest
                        for name, digest in row[key].items()}
        write_json(library_dir / "linked-third-party-licenses.json", inventory)
        if target.startswith("android-"):
            shutil.copyfile(package / "consumer-link-elf.txt", library_dir / "consumer-link-elf.txt")
        shutil.copyfile(package / "include/v8-gn.h", library_dir / "include/v8-gn.h")
        marker = library_dir / ".version"
        marker.write_text(locked["sourceTag"] + "\n", encoding="utf-8")
        components[target] = {
            "versionPath": marker.relative_to(destination).as_posix(),
            "files": hashes(destination, files_under(library_dir)),
        }
        public = {name: digest for name, digest in hashes(package / "include", files_under(package / "include")).items()
                  if name != "v8-gn.h"}
        shared = destination / platform_name / "include"
        if platform_name not in platforms:
            shutil.copytree(package / "include", shared, ignore=shutil.ignore_patterns("v8-gn.h"))
            (shared / ".version").write_text(locked["sourceTag"] + "\n", encoding="utf-8")
            platforms[platform_name] = public
        elif platforms[platform_name] != public:
            raise ValueError(f"Public {platform_name} headers differ across ABIs")
        revisions.append(f"=== {target} ===\n{(package / 'dependency-revisions.txt').read_text().rstrip()}\n")
        metadata[target] = {name: info[name] for name in (
            "clang", "gn", "ninja", "pointerCompression", "effectiveArgs", "compatibilityNotes",
        )}
        if current_patches:
            metadata[target]["sourcePatches"] = current_patches
        if target == "android-arm64":
            metadata[target].update({name: info[name] for name in ("arm64OptMode", "v8OptimizationFlag", "builtinsPgo")
                                     if name in info})

    if not receipt or (requested is not None and set(components) != set(requested)) or (
        arm64_opt_mode == "size" and "android-arm64" not in components
    ):
        raise ValueError("The target packages do not cover the requested Magma bundle")
    patches = [patches_by_path[path] for path in sorted(patches_by_path)]
    patch_lines = ""
    if patches:
        entries = "\n".join(
            f"- {entry['path']} (sha256: {entry['sha256']}"
            + (f", status: {entry['status']}" if "status" in entry else "")
            + ")"
            for entry in patches
        )
        patch_lines = f"Applied Magma source patches:\n{entries}\n"
    orig_notice = destination / NOTICE
    (orig_notice / "SOURCE.txt").write_text(
        f"V8 {receipt['sourceTag']}\n{receipt['sourceRepository']}\n"
        f"Revision {receipt['sourceRevision']}\n"
        f"{patch_lines}"
        "The source-build bundle includes the upstream licenses for its linked third-party components.\n",
        encoding="utf-8",
    )
    deps = destination / "dependency-revisions.txt"
    deps.write_text("\n".join(sorted(revisions)), encoding="utf-8")
    info_file = destination / "BUILD_INFO.json"
    write_json(info_file, receipt | {
        "profile": "magma", "pointerCompression": pc == "on",
        "abis": [TARGETS[target] for target in TARGETS if target in components],
        "targets": metadata, "licenseFiles": hashes(destination, files_under(orig_notice)),
        **{tool: {target: entry[tool] for target, entry in metadata.items()} for tool in ("clang", "gn", "ninja")},
        **({"sourcePatches": patches} if patches else {}),
    })
    for platform_name in platforms:
        shared = destination / platform_name / "include"
        relative = shared.relative_to(destination)
        components[f"{platform_name}-include"] = {
            "versionPath": (relative / ".version").as_posix(),
            "headers": {"path": relative.as_posix(), **header_tree(shared)},
            "files": hashes(destination, [info_file, deps, *files_under(orig_notice), *files_under(shared)]),
        }
    write_json(destination / "prebuilts.lock.json", receipt | {
        "sourceKind": "official-source", "upstreamVersion": receipt["sourceTag"], "components": components,
    })
    verify_bundle(destination)
    return metrics


def verify_bundle(root):
    lock = load_json(root / "prebuilts.lock.json")
    info = load_json(root / "BUILD_INFO.json")
    if lock["sourceKind"] != "official-source" or lock["sourceTag"] != lock["upstreamVersion"] or (
        source_receipt(lock) != source_receipt(info)
    ):
        raise ValueError("Invalid Magma lock or build metadata")
    covered = set()
    for name, component in lock["components"].items():
        directory = DIRECTORIES[name] if name in DIRECTORIES else f"{name.removesuffix('-include')}/include"
        marker = f"{directory}/.version"
        if component["versionPath"] != marker or bundle_path(root, marker).read_text().strip() != lock["sourceTag"]:
            raise ValueError(f"Invalid version marker for {name}")
        files = component["files"]
        if name in DIRECTORIES and not {f"{directory}/libv8_monolith.a", f"{directory}/include/v8-gn.h"} <= files.keys():
            raise ValueError(f"Missing locked library or ABI header for {name}")
        for relative, digest in files.items():
            verify_file(root, relative, digest)
            covered.add(relative)
        if name not in DIRECTORIES:
            headers = component["headers"]
            if name not in ("android-include", "macos-include") or headers["path"] != directory or (
                {"path": directory, **header_tree(root / directory)} != headers
            ) or (root / directory / "v8-gn.h").exists():
                raise ValueError(f"Invalid shared header tree for {name}")
    actual = {path.relative_to(root).as_posix() for path in files_under(root)}
    if actual - {"prebuilts.lock.json"} != covered:
        raise ValueError("Magma lock file coverage differed from the bundle contents")


def summary(metrics, pc, arm64_opt_mode):
    variant = f" · Android ARM64 {arm64_opt_mode}" if "android-arm64" in metrics else ""
    heading = [
        f"### Magma pc-{pc}{variant}", "",
        "| Target | Archive bytes | Stripped .so bytes | .text | .rodata | .eh_frame | .ARM.exidx "
        "| Pointer compression | Builtins PGO | LOAD and RELRO | Third-party |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- | ---: |",
    ]
    for target, link in sorted(metrics.items()):
        aligned = ("Native JS/Wasm passed" if "pageSize" not in link else
                   f"{link['pageSize'] // 1024} KiB, ends " +
                   ", ".join(hex(segment["endAddress"]) for segment in link["gnuRelro"]))
        sections = link.get("sectionBytes", {})
        sizes = " | ".join(str(sections.get(name, "—")) for name in (".text", ".rodata", ".eh_frame", ".ARM.exidx"))
        heading.append(f"| {target} | {link['archiveBytes']} | {link.get('strippedSharedObjectBytes', '—')} | "
                       f"{sizes} | {str(link['pointerCompression']).lower()} | "
                       f"{link.get('builtinsPgo', {}).get('status', '—')} | {aligned} | "
                       f"{link['linkedThirdPartyCount']} |")
    return "\n".join(heading) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", nargs="+", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--pc", choices=("on", "off"), required=True)
    parser.add_argument("--arm64-opt-mode", choices=ARM64_OPT_MODES, default="speed")
    parser.add_argument("--builtins-pgo", choices=PGO_MODES, default="auto")
    parser.add_argument("--targets", help="Comma-separated list of required targets")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    requested = args.targets.split(",") if args.targets else None
    with TemporaryDirectory(prefix="magma-assemble-") as temporary:
        workspace = Path(temporary)
        packages = [extract_package(path, workspace / str(index)) if path.is_file() else path
                    for index, path in enumerate(args.packages)]
        staging = workspace / "bundle"
        metrics = assemble(packages, staging, args.pc, requested, args.arm64_opt_mode, args.builtins_pgo)
        version = load_json(staging / "BUILD_INFO.json")["sourceTag"]
        subset = "" if set(metrics) == set(TARGETS) else "-" + "_".join(sorted(metrics))
        variant = "-size" if args.arm64_opt_mode == "size" else ""
        base = f"v8-{version}-magma-pc-{args.pc}{subset}{variant}"
        if args.builtins_pgo == "off":
            base += "-pgo-off"
        archive = args.output / f"{base}.tar.gz"
        write_tar_gz(staging, archive, base)
        (args.output / f"{base}.sha256").write_text(f"{file_digest(archive)}  {archive.name}\n", encoding="utf-8")
        text = summary(metrics, args.pc, args.arm64_opt_mode)
        print(text)
        if github_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(github_summary).open("a", encoding="utf-8") as stream:
                stream.write(text + "\n")


if __name__ == "__main__":
    main()
