"""Resolve the Magma matrix and generate its GN arguments."""

import argparse
import json
import os
from pathlib import Path
import re
import sys

from magma_builtins_pgo import PGO_MODES, PROFILE_ROOT, discover_profile, with_profile
from magma_provenance import apply_source_patch, write_json
from v8_version import Version, resolve


ROOT = Path(__file__).resolve().parents[1]
MAGMA_LOCK = ROOT / "versions/magma.lock"
TARGETS = {"android-arm64": "arm64-v8a", "android-arm": "armeabi-v7a", "macos-arm64": "arm64"}
DEFAULT_TARGETS = ",".join(TARGETS)
ARM64_OPT_MODES = ("speed", "size")
NDK_VERSION = "30.0.16248370"
ANDROID_API = 24
V8_REPOSITORY = "https://chromium.googlesource.com/v8/v8.git"
DEPOT_REPOSITORY = "https://chromium.googlesource.com/chromium/tools/depot_tools.git"

TRIMMED_GN_ARGS = {
    "v8_enable_continuation_preserved_embedder_data": False,
    "v8_enable_extensible_ro_snapshot": False,
    "v8_enable_lazy_source_positions": True,
    "v8_enable_v8_checks": False,
    "v8_enable_debug_code": False,
    "v8_enable_handle_zapping": False,
    "v8_enable_verify_csa": False,
    "v8_enable_verify_write_barriers": False,
    "v8_enable_memory_accounting_checks": False,
}


def load_magma_lock(path=MAGMA_LOCK):
    return Version.from_lock(path.read_text(encoding="utf-8").strip())


def validate_release_revision(revision):
    cleaned = (revision or "").strip()
    if cleaned and not re.fullmatch(r"[1-9][0-9]*", cleaned):
        raise ValueError("release_revision must be empty or a positive integer")
    return cleaned


def matrix(targets, pointer_compression, arm64_opt_mode="speed"):
    selected = [part.strip() for part in targets.split(",")]
    if len(set(selected)) != len(selected) or any(target not in TARGETS for target in selected):
        raise ValueError("Use distinct targets from " + DEFAULT_TARGETS)
    if pointer_compression not in ("true", "false", "both"):
        raise ValueError("pointer_compression must be true, false or both")
    if arm64_opt_mode not in (*ARM64_OPT_MODES, "both"):
        raise ValueError("arm64_opt_mode must be speed, size or both")
    flavor = {"true": ["on"], "false": ["off"], "both": ["on", "off"]}[pointer_compression]
    modes = ARM64_OPT_MODES if arm64_opt_mode == "both" else (arm64_opt_mode,)
    return [
        {"target": target, "pc": pc, "arm64_opt_mode": mode,
         "runner": "macos-26" if target == "macos-arm64" else "ubuntu-24.04"}
        for target in selected
        for pc in (["off"] if target == "android-arm" else flavor)
        for mode in (modes if target == "android-arm64" else ("speed",))
    ], flavor


def check_selection(target, pointer_compression, arm64_opt_mode):
    if (target not in TARGETS or pointer_compression not in ("0", "1")
            or arm64_opt_mode not in ARM64_OPT_MODES
            or (target != "android-arm64" and arm64_opt_mode != "speed")):
        raise ValueError("Invalid Magma target, V8_POINTER_COMPRESSION or V8_ARM64_OPT_MODE")


def baseline_gn_arguments(target, pointer_compression, source, arm64_opt_mode="speed"):
    check_selection(target, pointer_compression, arm64_opt_mode)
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
    if target == "android-arm64":
        size = arm64_opt_mode == "size"
        text += (f"\nis_high_end_android = {str(not size).lower()}\n"
                 f"optimize_for_size = {str(size).lower()}\n")
        if size:
            text += "v8_magma_android_arm64_size = true\n"
    if enabled:
        text += (
            "\n# Use PartitionAlloc internally without interposing the embedder's allocator.\n"
            "use_allocator_shim = false\n"
        )
    return text + (
        f"\nv8_enable_pointer_compression = {pc}\n"
        f"v8_enable_pointer_compression_shared_cage = {pc}\n"
        f"v8_enable_static_roots = {pc}\n"
        # V8 BUILD.gn disables short calls on ARM64 without pointer compression.
        # With the shared cage, short calls and external code space work with
        # the sandbox disabled. Specify booleans so GN reports the effective values.
        f"v8_enable_short_builtin_calls = {pc}\n"
        f"v8_enable_external_code_space = {pc}\n"
        f"# {reason}\nv8_enable_builtins_optimization = {str(pgo).lower()}\n"
    )


def build_configuration(target, pointer_compression, source, arm64_opt_mode="speed", *,
                        version=None, builtins_pgo="auto", profiles=PROFILE_ROOT):
    arguments = baseline_gn_arguments(target, pointer_compression, source, arm64_opt_mode)
    if target != "android-arm64":
        return arguments, None
    pc = "on" if pointer_compression == "1" else "off"
    selected, summary = discover_profile(profiles, version, pc, arm64_opt_mode, arguments, builtins_pgo)
    return with_profile(arguments, selected) if selected else arguments, summary


def gn_arguments(target, pointer_compression, source, arm64_opt_mode="speed", **options):
    return build_configuration(target, pointer_compression, source, arm64_opt_mode, **options)[0]


def effective_gn_args(arguments):
    return dict(re.findall(
        r"^(\w+)\n[ \t]+Current value(?: \(from the default\))? = ([^\n]+)",
        arguments, re.MULTILINE,
    ))


def validate_pgo_gn(arguments, receipt):
    flags = effective_gn_args(arguments)
    enabled = receipt["enabled"]
    selected = flags.get("v8_builtins_profiling_log_file", "").strip()
    if (flags.get("v8_enable_builtins_optimization", "").strip() != str(enabled).lower()
            or flags.get("v8_enable_builtins_profiling", "").strip() != "false"
            or enabled != (selected not in ("", '""', '"default"'))
            or (enabled and flags.get("v8_enable_builtins_reordering", "").strip() != "true")):
        raise ValueError("Android ARM64 builtins PGO GN arguments disagree with the profile receipt")


def validate_gn(arguments, target, pointer_compression, arm64_opt_mode="speed", *, historical=False):
    check_selection(target, pointer_compression, arm64_opt_mode)
    enabled = pointer_compression == "1" and target != "android-arm"
    effective = effective_gn_args(arguments)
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
    redlines = {"v8_monolithic": True, "v8_use_host_cpu_arm_features": False}
    if not historical:
        required |= redlines | TRIMMED_GN_ARGS | {
            "v8_enable_short_builtin_calls": enabled, "v8_enable_external_code_space": enabled,
        }
        if target == "android-arm64":
            required |= {"is_high_end_android": arm64_opt_mode == "speed",
                         "optimize_for_size": arm64_opt_mode == "size"}
            if arm64_opt_mode == "size":
                required["v8_magma_android_arm64_size"] = True
    for name, value in (required | redlines).items():
        if effective.get(name, "").strip() != str(value).lower():
            raise ValueError(f"{target}: expected {name} = {str(value).lower()} in GN arguments")
    if (not historical and target == "android-arm64" and arm64_opt_mode == "speed"
            and effective.get("v8_magma_android_arm64_size", "").strip() == "true"):
        raise ValueError(f"{target}: unexpected v8_magma_android_arm64_size = true in speed build")
    if not historical:
        cfi = effective.get("v8_control_flow_integrity", "").strip()
        arm_cfi = effective.get("arm_control_flow_integrity", "").strip()
        if cfi not in ("true", "false"):
            raise ValueError(f"{target}: missing boolean v8_control_flow_integrity in GN arguments")
        if arm_cfi not in ('"none"', '"pac"', '"standard"') and (arm_cfi or target != "android-arm"):
            raise ValueError(f"{target}: missing or invalid arm_control_flow_integrity in GN arguments")
        required |= {"v8_control_flow_integrity": cfi == "true",
                     "arm_control_flow_integrity": json.loads(arm_cfi) if arm_cfi else None}
    return required


def validate_arm64_optimization(cflags, mode):
    optimizations = re.findall(r"(?<!\S)-O(?:[0-3sgz]|fast)(?!\S)", cflags)
    effective = optimizations[-1] if optimizations else None
    expected = ("-Os", "-Oz") if mode == "size" else ("-O2", "-O3")
    if effective not in expected:
        raise ValueError(f"Android ARM64 {mode}: expected V8 core optimization {expected}, got {effective}")
    return effective


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(dest="command", required=True)
    plan = command.add_parser("plan")
    plan.add_argument("--version", default="locked")
    plan.add_argument("--targets", default=DEFAULT_TARGETS)
    plan.add_argument("--pointer-compression", choices=("true", "false", "both"), default="both")
    plan.add_argument("--arm64-opt-mode", choices=(*ARM64_OPT_MODES, "both"), default="speed")
    plan.add_argument("--release-revision", default="")
    args = command.add_parser("args")
    args.add_argument("target", choices=TARGETS)
    args.add_argument("pointer_compression", choices=("0", "1"))
    args.add_argument("source", type=Path)
    args.add_argument("--arm64-opt-mode", choices=ARM64_OPT_MODES, default="speed")
    args.add_argument("--builtins-pgo", choices=PGO_MODES, default="auto")
    args.add_argument("--version-lock", type=Path)
    args.add_argument("--pgo-receipt", type=Path)
    check = command.add_parser("check")
    check.add_argument("target", choices=TARGETS)
    check.add_argument("pointer_compression", choices=("0", "1"))
    check.add_argument("args", type=Path)
    check.add_argument("--arm64-opt-mode", choices=ARM64_OPT_MODES, default="speed")
    check.add_argument("--pgo-receipt", type=Path)
    optimization = command.add_parser("check-optimization")
    optimization.add_argument("cflags", type=Path)
    optimization.add_argument("arm64_opt_mode", choices=ARM64_OPT_MODES)
    patch = command.add_parser("patch")
    patch.add_argument("source", type=Path)
    patch.add_argument("--target", choices=TARGETS)
    patch.add_argument("--arm64-opt-mode", choices=ARM64_OPT_MODES, default="speed")
    options = parser.parse_args()
    if options.command == "args":
        version = load_magma_lock(options.version_lock) if options.version_lock else None
        arguments, receipt = build_configuration(options.target, options.pointer_compression, options.source,
                                                 options.arm64_opt_mode, version=version,
                                                 builtins_pgo=options.builtins_pgo)
        if receipt:
            print(f"Android ARM64 builtins PGO ({options.builtins_pgo}): {receipt['status']}", file=sys.stderr)
            if options.pgo_receipt:
                write_json(options.pgo_receipt, receipt)
        print(arguments, end="")
    elif options.command == "check":
        listing = options.args.read_text(encoding="utf-8")
        validate_gn(listing, options.target, options.pointer_compression, options.arm64_opt_mode)
        if options.pgo_receipt and options.target == "android-arm64":
            validate_pgo_gn(listing, json.loads(options.pgo_receipt.read_text(encoding="utf-8")))
    elif options.command == "patch":
        apply_source_patch(options.source, options.target, options.arm64_opt_mode)
    elif options.command == "check-optimization":
        flag = validate_arm64_optimization(options.cflags.read_text(), options.arm64_opt_mode)
        print(f"Android ARM64 {options.arm64_opt_mode} V8 core optimization: {flag}")
    else:
        revision = validate_release_revision(options.release_revision)
        builds, flavors = matrix(options.targets, options.pointer_compression, options.arm64_opt_mode)
        targets = dict.fromkeys(build["target"] for build in builds)
        modes = list(dict.fromkeys(build["arm64_opt_mode"] for build in builds
                                   if build["target"] == "android-arm64")) or ["speed"]
        version = load_magma_lock() if options.version.strip() in ("", "locked") else resolve(options.version)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
            for name, value in {
                "version": version.version, "lock": version.lock(), "ndk": NDK_VERSION,
                "matrix": json.dumps({"include": builds}), "flavors": json.dumps(flavors),
                "targets": ",".join(targets),
                "arm64_modes": json.dumps(modes),
                "release_revision": revision,
                "full_matrix": str(len(flavors) == 2 and targets.keys() == TARGETS.keys()
                                   and "speed" in modes).lower(),
            }.items():
                print(f"{name}={value}", file=stream)


if __name__ == "__main__":
    main()
