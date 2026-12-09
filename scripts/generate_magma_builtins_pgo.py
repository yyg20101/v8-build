"""Collect ARM64 builtins counts with V8's Android snapshot toolchain."""

import argparse
from collections import Counter
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from magma_builtins_pgo import configuration_digest, profile_identity, profile_path, with_profile
from magma_config import ARM64_OPT_MODES, MAGMA_LOCK, ROOT, baseline_gn_arguments, load_magma_lock, validate_gn
from magma_provenance import file_digest, output, verify_source_patch, write_json


WORKLOAD = ROOT / "scripts/benchmarks/magma_pgo_workload.js"
SNAPSHOT = "//:run_mksnapshot_default"
TOOLCHAIN = "//build/toolchain/linux:clang_x64_v8_arm64"
PROFILE_WARNING = re.compile(r"rejected profile data|hash .*not match|incompatible (?:builtin|profile)|"
                             r"can't read log file|unrecognized flag", re.IGNORECASE)


def run_logged(command, cwd, log):
    print("+", *(str(arg) for arg in command), flush=True)
    with log.open("w", encoding="utf-8") as stream, subprocess.Popen(
        command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
    ) as process:
        for line in process.stdout:
            print(line, end="", flush=True)
            stream.write(line)
        if code := process.wait():
            raise subprocess.CalledProcessError(code, command)
    return log.read_text(encoding="utf-8")


def snapshot_args(gn, source, build, *, optimized):
    args = output(gn, "desc", build, SNAPSHOT, "args", cwd=source).split()
    required = {"--target_os=android", "--target_arch=arm64"}
    profile_flags = {"--turbo-profiling-input", "--abort-on-bad-builtin-profile-data", "--reorder-builtins"}
    if (not required.issubset(args) or "--turbo-profiling" in args or
            (set(args) & profile_flags) != (profile_flags if optimized else set())):
        raise ValueError("GN did not select the expected production Android ARM64 snapshot command")
    return args


def builtin_order(assembly):
    names = re.findall(r"^[ \t]*Builtins_([A-Za-z0-9_]+):[ \t]*$",
                       assembly.read_text(encoding="utf-8"), re.MULTILINE)
    if not names or len(names) != len(set(names)):
        raise ValueError(f"Could not read the emitted builtin order from {assembly}")
    return names


def c3_reordered(baseline, optimized):
    if len(baseline) != len(optimized) or set(baseline) != set(optimized):
        raise ValueError("The production snapshots emitted different sets of builtins")
    changes = sum(before != after for before, after in zip(baseline, optimized, strict=True))
    if not changes:
        raise ValueError("The Android ARM64 snapshot did not apply C3 builtin reordering")
    return changes


def profile_stats(path):
    counts = Counter()
    with path.open(encoding="utf-8") as stream:
        for row in stream:
            marker, _, _ = row.partition(",")
            counts[marker] += 1
    required = ("builtin_hash", "builtin_count", "block_count", "block_hint")
    if any(not counts[marker] for marker in required):
        raise ValueError("The upstream get_hints.py output has no usable builtin profile")
    return {marker: counts[marker] for marker in required}


def generate(work, lock, pointer_compression, mode, destination, jobs):
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise ValueError("Run on Linux x86_64 with the Android ARM64 snapshot toolchain")
    version = load_magma_lock(lock)
    pc = "on" if pointer_compression == "1" else "off"
    source = work / "v8"
    logs = destination / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    if not (source / ".git").exists():
        env = os.environ | {
            "V8_PROFILE": "magma", "V8_TARGET": "android-arm64", "V8_LOCK_FILE": str(lock),
            "V8_POINTER_COMPRESSION": pointer_compression, "V8_ARM64_OPT_MODE": mode, "V8_BUILD_JOBS": str(jobs),
        }
        subprocess.run([ROOT / "scripts/build-v8.sh", "--prepare-only", work], env=env, check=True)
    for checkout, revision in ((source, version.revision), (work / "depot_tools", version.depot_tools)):
        if output("git", "rev-parse", "HEAD", cwd=checkout) != revision:
            raise ValueError(f"Unexpected pinned source in {checkout.name}")
    verify_source_patch(source, "android-arm64", mode)

    gn = source / "buildtools/linux64/gn"
    ninja = source / "third_party/ninja/ninja"
    build = source / "out/magma-builtins-pgo"
    build.mkdir(parents=True, exist_ok=True)
    baseline = baseline_gn_arguments("android-arm64", pointer_compression, source, mode)
    compiler_args = '\ncc_wrapper = "sccache"\n' if os.environ.get("V8_USE_SCCACHE") == "1" else ""

    def configure(arguments, stage, *switches):
        (build / "args.gn").write_text(arguments + compiler_args, encoding="utf-8")
        run_logged([gn, "gen", build, "--fail-on-unused-args", *switches], source, logs / f"{stage}-gn.log")
        listing = output(gn, "args", build, "--list", cwd=source)
        (logs / f"{stage}-args.txt").write_text(listing + "\n", encoding="utf-8")
        validate_gn(listing, "android-arm64", pointer_compression, mode)

    configure(baseline, "baseline")
    snapshot_args(gn, source, build, optimized=False)
    deps = output(gn, "desc", build, SNAPSHOT, "deps", cwd=source)
    if f"//:mksnapshot({TOOLCHAIN})" not in deps:
        raise ValueError("Android GN did not resolve the ARM64 simulator snapshot toolchain")

    label = f"//:d8({TOOLCHAIN})"
    with TemporaryDirectory(prefix="magma-pgo-driver-", dir=source) as temporary:
        # GN only emits non-default toolchain targets reachable from a dependency.
        driver = Path(temporary)
        (driver / "BUILD.gn").write_text(
            'import("//gni/snapshot_toolchain.gni")\n'
            'group("magma_pgo_driver") {\n'
            '  deps = [ "//:d8($v8_snapshot_toolchain)" ]\n'
            '}\n', encoding="utf-8",
        )
        configure(baseline + "\nv8_enable_builtins_profiling = true\n", "instrumented",
                  f"--root-target=//{driver.name}")
        if "V8_TARGET_ARCH_ARM64" not in output(gn, "desc", build, label, "defines", cwd=source).split():
            raise ValueError("The instrumented d8 does not target ARM64 builtins")
        d8 = build / "clang_x64_v8_arm64/d8"
        run_logged([ninja, "-C", build, "-j", str(jobs), d8.relative_to(build)], source, logs / "build-d8.log")

    raw = logs / "builtins-counts.log"
    raw.unlink(missing_ok=True)
    sample = run_logged([d8, "--random-seed=20241209", f"--turbo-profiling-output={raw}", WORKLOAD],
                        source, logs / "workload.log")
    if not re.search(r"^MAGMA_PGO_WORKLOAD_OK \d+ \d+$", sample, re.MULTILINE) or (
        re.search(r"warning|fatal|error", sample, re.IGNORECASE)
    ):
        raise ValueError("The d8 workload did not finish with clean output")
    if not raw.is_file() or raw.stat().st_size == 0:
        raise ValueError("Instrumented d8 did not emit raw builtin counters")
    # GN expects out/ inputs to have a generator dependency. Use a source input
    # outside that directory, just as the production build does.
    profile = work / "candidate.profile"
    run_logged([sys.executable, source / "tools/builtins-pgo/get_hints.py", raw, profile],
               source, logs / "get-hints.log")
    stats = profile_stats(profile)

    orders, embedded_digest = {}, None
    for stage, optimized in (("optimized", True), ("unprofiled", False)):
        configure(with_profile(baseline, profile) if optimized else baseline, stage)
        snapshot_args(gn, source, build, optimized=optimized)
        assemble = run_logged([ninja, "-C", build, "-j", str(jobs), "run_mksnapshot_default"],
                              source, logs / f"{stage}-mksnapshot.log")
        if PROFILE_WARNING.search(assemble):
            raise ValueError(f"The {stage} Android mksnapshot reported a profile problem")
        embedded = build / "gen/embedded.S"
        orders[stage] = builtin_order(embedded)
        if optimized:
            embedded_digest = file_digest(embedded)
    reordered = c3_reordered(orders["unprofiled"], orders["optimized"])
    output_path = profile_path(destination / "profiles/magma", version, pc)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(profile, output_path)
    receipt = profile_identity(version, pc) | {
        "sha256": file_digest(output_path), "workloadSha256": file_digest(WORKLOAD),
        "trainingToolchain": TOOLCHAIN, "records": stats,
        "configurations": {mode: {
            "androidSnapshot": "passed", "configSha256": configuration_digest(baseline, mode),
            "reorderedBuiltins": reordered, "embeddedSha256": embedded_digest,
        }},
    }
    if os.environ.get("GITHUB_RUN_ID"):
        receipt["workflowRun"] = (
            f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
            f"/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        )
        receipt["workflowCommit"] = os.environ["GITHUB_SHA"]
    write_json(output_path.with_suffix(".lock.json"), receipt)
    message = (f"Validated {output_path.name} for V8 {version.version}, PC {pc}, {mode}. "
               f"Android ARM64 mksnapshot reordered {reordered} builtins. SHA-256 {receipt['sha256']}")
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            print(message, file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--lock", type=Path, default=MAGMA_LOCK)
    parser.add_argument("--pc", choices=("on", "off"), required=True)
    parser.add_argument("--arm64-opt-mode", choices=ARM64_OPT_MODES, default="speed")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs requires a positive integer")
    generate(args.work.resolve(), args.lock.resolve(), "1" if args.pc == "on" else "0",
             args.arm64_opt_mode, args.output.resolve(), args.jobs)


if __name__ == "__main__":
    main()
