"""Resolve the Magma matrix and generate its GN arguments."""

import argparse
import json
import os
from pathlib import Path
import re

from v8_version import resolve


ROOT = Path(__file__).resolve().parents[1]
TARGETS = {"android-arm64": "arm64-v8a", "android-arm": "armeabi-v7a", "macos-arm64": "arm64"}
DEFAULT_TARGETS = ",".join(TARGETS)
NDK_VERSION = "30.0.16248370"
ANDROID_API = 24
V8_REPOSITORY = "https://chromium.googlesource.com/v8/v8.git"
DEPOT_REPOSITORY = "https://chromium.googlesource.com/chromium/tools/depot_tools.git"


def matrix(targets, pointer_compression):
    selected = [part.strip() for part in targets.split(",")]
    if len(set(selected)) != len(selected) or any(target not in TARGETS for target in selected):
        raise ValueError("Use distinct targets from " + DEFAULT_TARGETS)
    if pointer_compression not in ("true", "false", "both"):
        raise ValueError("pointer_compression must be true, false or both")
    flavor = {"true": ["on"], "false": ["off"], "both": ["on", "off"]}[pointer_compression]
    return [
        {"target": target, "pc": pc,
         "runner": "macos-26" if target == "macos-arm64" else "ubuntu-24.04"}
        for target in selected
        for pc in (["off"] if target == "android-arm" else flavor)
    ], flavor


def gn_arguments(target, pointer_compression, source):
    if target not in TARGETS or pointer_compression not in ("0", "1"):
        raise ValueError("Invalid Magma target or V8_POINTER_COMPRESSION")
    configs = ROOT / "args/magma"
    names = ["common.gn"]
    if target.startswith("android-"):
        names.append("android-common.gn")
    names.append(f"{target}.gn")
    enabled = pointer_compression == "1" and target != "android-arm"
    pc = str(enabled).lower()
    # Upstream's 64-bit profiles require the sandbox. The 32-bit default
    # profile is an optional DEPS checkout and must exist before it is used.
    pgo = target == "android-arm" and (source / "tools/builtins-pgo/profiles/x86.profile").is_file()
    if pgo:
        reason = "Pinned upstream x86 builtins profile."
    elif target == "android-arm":
        reason = "Upstream x86 builtins profile is not present in the pinned checkout."
    else:
        reason = "Upstream ARM64 builtins profiles require the V8 sandbox."
    text = "\n".join((configs / name).read_text() for name in names)
    if enabled:
        text += (
            "\n# Use PartitionAlloc internally without interposing the embedder's allocator.\n"
            "use_allocator_shim = false\n"
        )
    return text + (
        f"\nv8_enable_pointer_compression = {pc}\n"
        f"v8_enable_pointer_compression_shared_cage = {pc}\n"
        f"v8_enable_static_roots = {pc}\n"
        f"# {reason}\nv8_enable_builtins_optimization = {str(pgo).lower()}\n"
    )


def validate_gn(arguments, target, pointer_compression):
    enabled = pointer_compression == "1" and target != "android-arm"
    effective = dict(re.findall(
        r"^(\w+)\n[ \t]+Current value(?: \(from the default\))? = ([^\n]+)",
        arguments, re.MULTILINE,
    ))
    required = {
        "is_official_build": True, "init_stack_vars_zero": True, "v8_monolithic_for_shared_library": True,
        "v8_enable_webassembly": True, "v8_enable_sparkplug": True, "v8_enable_maglev": True,
        "v8_enable_turbofan": True, "v8_enable_cluster_build": True, "v8_enable_snapshot_compression": True,
        "v8_enable_sandbox": False, "use_thin_lto": False, "is_cfi": False, "exclude_unwind_tables": False,
        "use_custom_libcxx": False, "use_custom_libunwind": False, "use_rtti": False, "enable_rust": False,
        "v8_enable_i18n_support": False, "v8_depend_on_icu_data_file": False, "v8_enable_temporal_support": False,
        "v8_enable_pointer_compression": enabled, "v8_enable_pointer_compression_shared_cage": enabled,
        "v8_enable_static_roots": enabled,
    }
    if enabled:
        required["use_allocator_shim"] = False
    for name, value in required.items():
        if effective.get(name, "").strip() != str(value).lower():
            raise ValueError(f"{target}: expected {name} = {str(value).lower()} in GN arguments")
    return required


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(dest="command", required=True)
    plan = command.add_parser("plan")
    plan.add_argument("--version", default="15.9.128.62")
    plan.add_argument("--targets", default=DEFAULT_TARGETS)
    plan.add_argument("--pointer-compression", choices=("true", "false", "both"), default="both")
    args = command.add_parser("args")
    args.add_argument("target", choices=TARGETS)
    args.add_argument("pointer_compression", choices=("0", "1"))
    args.add_argument("source", type=Path)
    check = command.add_parser("check")
    check.add_argument("target", choices=TARGETS)
    check.add_argument("pointer_compression", choices=("0", "1"))
    check.add_argument("args", type=Path)
    options = parser.parse_args()
    if options.command == "args":
        print(gn_arguments(options.target, options.pointer_compression, options.source), end="")
    elif options.command == "check":
        validate_gn(options.args.read_text(), options.target, options.pointer_compression)
    else:
        builds, flavors = matrix(options.targets, options.pointer_compression)
        targets = dict.fromkeys(build["target"] for build in builds)
        version = resolve(options.version)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
            for name, value in {
                "version": version.version, "lock": version.lock(), "ndk": NDK_VERSION,
                "matrix": json.dumps({"include": builds}), "flavors": json.dumps(flavors),
                "targets": ",".join(targets),
                "full_matrix": str(len(flavors) == 2 and targets.keys() == TARGETS.keys()).lower(),
            }.items():
                print(f"{name}={value}", file=stream)


if __name__ == "__main__":
    main()
