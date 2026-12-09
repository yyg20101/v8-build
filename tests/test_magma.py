import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from assemble_magma_bundle import NOTICE, assemble, header_tree, verify_bundle
from check_android_elf import check_elf, check_magma_elf
from check_magma_v8_updates import LABEL, MARKER, TITLE, update_kind, upsert_issue
from generate_magma_builtins_pgo import c3_reordered, profile_stats
from magma_archive import write_tar_gz
from magma_builtins_pgo import configuration_digest, profile_identity, profile_path
from magma_config import (
    ANDROID_API, DEPOT_REPOSITORY, NDK_VERSION, ROOT, TARGETS, V8_REPOSITORY,
    TRIMMED_GN_ARGS, baseline_gn_arguments, build_configuration, gn_arguments, load_magma_lock,
    main as magma_config_main, matrix, validate_arm64_optimization, validate_gn, validate_pgo_gn,
    validate_release_revision,
)
from magma_provenance import (
    ANDROID_ARM64_SIZE_PATCH, TURBOLEV_PATCH, apply_source_patch, copy_licenses, file_digest,
    source_patch_receipt, verify_source_patch, write_json,
)
from publish_magma import bundle_pair, publish, release_notes, release_tag
from v8_version import Version


VERSION = "15.9.128.62"
TAG = f"v8-{VERSION}-magma"
REPOSITORY = "example/v8-build"


def gn_listing(args, target):
    entries = re.findall(r"^(\w+) = ([^\n]+)", args, re.MULTILINE)
    defaults = {"v8_control_flow_integrity": "true" if target == "android-arm64" else "false"}
    if target != "android-arm":
        defaults["arm_control_flow_integrity"] = '"standard"' if target == "android-arm64" else '"none"'
    lines = [f"{name}\n    Current value = {value}" for name, value in entries]
    lines.extend(f"{name}\n    Current value (from the default) = {value}" for name, value in defaults.items())
    return "\n\n".join(lines)


def elf_report(machine):
    is_arm64 = machine == "AArch64"
    unwind = ".eh_frame" if is_arm64 else ".ARM.exidx"
    return (
        f"Machine: {machine}\n"
        f"  LOAD 0x000000 0x000000 0x000000 0x028000 0x028000 R E {'0x4000' if is_arm64 else '0x1000'}\n"
        "  GNU_RELRO 0x028000 0x02c000 0x02c000 0x001000 0x004000 R 0x1\n"
        "  [ 8] .rodata PROGBITS 00000100 000100 000010 00 A 0 0 4\n"
        f"  [ 9] {unwind} PROGBITS 00000200 000200 000020 00 A 0 0 4\n"
        "  [10] .text PROGBITS 00000300 000300 000abc 00 AX 0 0 4\n"
        "Symbol table '.dynsym' contains 4 entries:\n"
        "  1: 000000 0 FUNC GLOBAL DEFAULT UND malloc@LIBC (2)\n"
        "  2: 000021 40 FUNC GLOBAL DEFAULT 10 magma_v8_smoke\n"
    )


class MagmaProfileTest(unittest.TestCase):
    def test_gn_arguments_keep_abi_settings_explicit(self):
        with TemporaryDirectory() as directory:
            source = Path(directory)
            for target in TARGETS:
                for pc in ("0", "1"):
                    with self.subTest(target=target, pc=pc):
                        args = gn_arguments(target, pc, source)
                        entries = re.findall(r"^(\w+) = ([^\n]+)", args, re.MULTILINE)
                        self.assertEqual(len(entries), len(dict(entries)))
                        listing = gn_listing(args, target)
                        effective = validate_gn(listing, target, pc)
                        self.assertEqual(effective["v8_enable_pointer_compression"], pc == "1" and target != "android-arm")
                        for name, value in TRIMMED_GN_ARGS.items():
                            self.assertIs(effective[name], value)
                        self.assertIs(effective["v8_enable_short_builtin_calls"], effective["v8_enable_pointer_compression"])
                        self.assertIs(effective["v8_enable_external_code_space"], effective["v8_enable_pointer_compression"])
                        self.assertEqual(effective["v8_control_flow_integrity"], target == "android-arm64")
                        self.assertEqual(effective["arm_control_flow_integrity"],
                                         {"android-arm64": "standard", "android-arm": None, "macos-arm64": "none"}[target])
                        self.assertIn("v8_enable_builtins_optimization = false", args)
                        self.assertIn("use_custom_libcxx = false", args)
                        if effective["v8_enable_pointer_compression"]:
                            self.assertFalse(effective["use_allocator_shim"])
                        if target.startswith("android-"):
                            self.assertIn("android_ndk_api_level = 24", args)
                            self.assertIn("use_ml_inliner = true", args)
                        else:
                            self.assertNotIn("android_ndk_api_level", args)
            profile = source / "tools/builtins-pgo/profiles/x86.profile"
            profile.parent.mkdir(parents=True)
            profile.touch()
            self.assertIn("v8_enable_builtins_optimization = true", gn_arguments("android-arm", "1", source))

    def test_every_pinned_gn_argument_blocks_a_regression(self):
        with TemporaryDirectory() as directory:
            target = "android-arm64"
            args = gn_arguments(target, "1", Path(directory))
            listing = gn_listing(args, target)
            for name, value in validate_gn(listing, target, "1").items():
                if not isinstance(value, bool) or name == "v8_control_flow_integrity":
                    continue
                with self.subTest(name=name):
                    changed = args.replace(f"{name} = {str(value).lower()}\n",
                                           f"{name} = {str(not value).lower()}\n")
                    self.assertNotEqual(changed, args)
                    with self.assertRaisesRegex(ValueError, name):
                        validate_gn(gn_listing(changed, target), target, "1")
            for name, value in (("v8_control_flow_integrity", "true"), ("arm_control_flow_integrity", '"standard"')):
                with self.subTest(name=name):
                    changed = listing.replace(
                        f"{name}\n    Current value (from the default) = {value}", "")
                    with self.assertRaisesRegex(ValueError, name):
                        validate_gn(changed, target, "1")

    def test_both_shares_a_single_32_bit_build(self):
        builds, flavors = matrix("android-arm64,android-arm,macos-arm64", "both")
        self.assertEqual(flavors, ["on", "off"])
        self.assertEqual(len(builds), 5)
        self.assertEqual([row["pc"] for row in builds if row["target"] == "android-arm"], ["off"])
        with self.assertRaisesRegex(ValueError, "distinct targets"):
            matrix("android-arm,android-arm", "true")

    def test_only_android_arm64_gets_the_size_axis(self):
        for selection, count in (("speed", 5), ("size", 5), ("both", 7)):
            with self.subTest(selection=selection):
                builds, _ = matrix(",".join(TARGETS), "both", selection)
                self.assertEqual(len(builds), count)
                self.assertEqual({row["target"] for row in builds if row["arm64_opt_mode"] == "size"},
                                 {"android-arm64"} if selection != "speed" else set())
        with self.assertRaisesRegex(ValueError, "arm64_opt_mode"):
            matrix("android-arm64", "both", "fast")
        with TemporaryDirectory() as directory:
            src = Path(directory)
            for mode in ("speed", "size"):
                for pc in ("0", "1"):
                    target = "android-arm64"
                    with self.subTest(mode=mode, pc=pc):
                        args = gn_arguments(target, pc, src, mode)
                        if mode == "speed":
                            self.assertNotIn("v8_magma_android_arm64_size", args)
                        else:
                            self.assertIn("v8_magma_android_arm64_size = true", args)
                        flags = validate_gn(gn_listing(args, target), target, pc, mode)
                        self.assertIs(flags["is_high_end_android"], mode == "speed")
                        self.assertIs(flags["optimize_for_size"], mode == "size")
                        if mode == "speed":
                            with self.assertRaisesRegex(ValueError, "v8_magma_android_arm64_size"):
                                validate_gn(gn_listing(args + "v8_magma_android_arm64_size = true\n", target),
                                            target, pc, "speed")
                        with self.assertRaisesRegex(ValueError, "is_high_end_android"):
                            validate_gn(gn_listing(args, target), target, pc, "size" if mode == "speed" else "speed")

    def test_plan_requires_both_modes_and_all_targets_to_publish(self):
        version = Version(VERSION, "a" * 40, "b" * 40)
        with TemporaryDirectory() as directory:
            output = Path(directory) / "github-output"
            for options, expected in (
                ([], "true"),
                (["--targets", "macos-arm64,android-arm,android-arm64"], "true"),
                (["--targets", "android-arm64"], "false"),
                (["--pointer-compression", "true"], "false"),
                (["--pointer-compression", "false"], "false"),
                (["--arm64-opt-mode", "size"], "false"),
                (["--arm64-opt-mode", "both"], "true"),
                (["--release-revision", "2"], "true"),
            ):
                with self.subTest(options=options):
                    output.write_text("")
                    with patch("magma_config.load_magma_lock", return_value=version), \
                            patch("magma_config.resolve") as resolve, \
                            patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), \
                            patch.object(sys, "argv", ["magma_config.py", "plan", *options]):
                        magma_config_main()
                    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                    self.assertEqual(values["full_matrix"], expected)
                    self.assertEqual(values["lock"], version.lock())
                    if "--release-revision" in options:
                        self.assertEqual(values["release_revision"], "2")
                    resolve.assert_not_called()
            for invalid in ("0", "v2", "2.1", "-1"):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "release_revision"):
                    validate_release_revision(invalid)

    def test_arm64_optimization_uses_clangs_last_optimization_flag(self):
        self.assertEqual(validate_arm64_optimization("  -fPIC\n  -O2\n", "speed"), "-O2")
        self.assertEqual(validate_arm64_optimization("  -O2\n  -Os\n", "size"), "-Os")
        with self.assertRaisesRegex(ValueError, "size.*-O2"):
            validate_arm64_optimization("  -Os\n  -O2\n", "size")
        with self.assertRaisesRegex(ValueError, "speed.*-Os"):
            validate_arm64_optimization("  -Os\n", "speed")

    def test_magma_lock_parses_and_profile_defaults_use_separate_pins(self):
        magma = load_magma_lock()
        expected = Version.from_lock((ROOT / "versions/magma.lock").read_text().strip())
        self.assertEqual(magma, expected)
        self.assertRegex(magma.version, r"^\d+\.\d+\.\d+\.\d+$")
        for profile in ("default", "magma"):
            with self.subTest(profile=profile):
                environment = {name: value for name, value in os.environ.items() if not name.startswith("V8_")}
                environment |= {"V8_PROFILE": profile, "V8_TARGET": "android-arm64"}
                lock = subprocess.check_output(
                    ["bash", "-c", 'source scripts/build-config.sh && cat "$lock"'],
                    cwd=ROOT, text=True, env=environment,
                )
                self.assertEqual(lock, (ROOT / f"versions/{profile}.lock").read_text())
        with TemporaryDirectory() as directory:
            path = Path(directory) / "magma.lock"
            path.write_text(magma.lock() + "\n")
            self.assertEqual(load_magma_lock(path), magma)
            for malformed in ("", "15.9.128.62 abc def\n", magma.lock() + "\nextra\n"):
                path.write_text(malformed)
                with self.assertRaisesRegex(ValueError, "two full Git revisions"):
                    load_magma_lock(path)

    def test_source_patch_keeps_the_base_revision_and_rejects_additional_edits(self):
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            source = repo / "src/compiler/turboshaft/turbolev-graph-builder.cc"
            source.parent.mkdir(parents=True)
            source.write_text(
                "#ifdef V8_ENABLE_CONTINUATION_PRESERVED_EMBEDDER_DATA\n"
                "    __ SetContinuationPreservedEmbedderData(data);\n"
                "    return maglev::ProcessResult::kContinue;\n"
                "  }\n"
                "#endif  // V8_ENABLE_CONTINUATION_PRESERVED_EMBEDDER_DATA\n"
            )
            gni = repo / "gni/v8.gni"
            gni.parent.mkdir()
            gni.write_text(
                "declare_args() {\n  # Includes files needed for correctness fuzzing.\n}\n\n"
                "} else if (is_debug && !v8_optimized_debug) {\n"
                '  v8_add_configs += [ "//build/config/compiler:no_optimize" ]\n'
                "} else if (((is_posix && !is_android) || is_win) && !using_sanitizer) {\n"
                "  # TODO(crbug.com/621335) Rework this so that we don't have the confusion\n"
            )
            initial = ["git", "-c", "user.name=Magma Test", "-c", "user.email=magma@example.invalid"]
            subprocess.run([*initial, "init", "-q"], cwd=repo, check=True)
            subprocess.run([*initial, "add", "."], cwd=repo, check=True)
            subprocess.run([*initial, "commit", "-qm", "V8 source fixture"], cwd=repo, check=True)
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo)
            apply_source_patch(repo, "android-arm64", "speed")
            verify_source_patch(repo, "android-arm64", "speed")
            self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo), head)
            self.assertIn("UNREACHABLE();", source.read_text())
            self.assertNotIn("v8_magma_android_arm64_size", gni.read_text())
            self.assertEqual([entry["path"] for entry in source_patch_receipt("android-arm64", "speed", source=repo)],
                             [TURBOLEV_PATCH.as_posix()])

            subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
            apply_source_patch(repo, "android-arm64", "size")
            verify_source_patch(repo, "android-arm64", "size")
            self.assertIn("v8_magma_android_arm64_size", gni.read_text())
            self.assertEqual([entry["path"] for entry in source_patch_receipt("android-arm64", "size", source=repo)],
                             [ANDROID_ARM64_SIZE_PATCH.as_posix(), TURBOLEV_PATCH.as_posix()])

            with source.open("a") as modified:
                modified.write("// unrecorded edit\n")
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                verify_source_patch(repo, "android-arm64", "size")

    def test_upstream_fixed_turbolev_patch_is_skipped_and_recorded(self):
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            source = repo / "src/compiler/turboshaft/turbolev-graph-builder.cc"
            source.parent.mkdir(parents=True)
            source.write_text(
                "#ifdef V8_ENABLE_CONTINUATION_PRESERVED_EMBEDDER_DATA\n"
                "    __ SetContinuationPreservedEmbedderData(data);\n"
                "    return maglev::ProcessResult::kContinue;\n"
                "  }\n"
                "#else\n"
                "  maglev::ProcessResult Process(maglev::GetContinuationPreservedEmbedderData*,\n"
                "                                const maglev::ProcessingState&) { UNREACHABLE(); }\n"
                "  maglev::ProcessResult Process(maglev::SetContinuationPreservedEmbedderData*,\n"
                "                                const maglev::ProcessingState&) { UNREACHABLE(); }\n"
                "#endif  // V8_ENABLE_CONTINUATION_PRESERVED_EMBEDDER_DATA\n"
            )
            initial = ["git", "-c", "user.name=Magma Test", "-c", "user.email=magma@example.invalid"]
            subprocess.run([*initial, "init", "-q"], cwd=repo, check=True)
            subprocess.run([*initial, "add", "."], cwd=repo, check=True)
            subprocess.run([*initial, "commit", "-qm", "Upstream fixed fixture"], cwd=repo, check=True)
            apply_source_patch(repo, "android-arm64", "speed")
            verify_source_patch(repo, "android-arm64", "speed")
            receipt = source_patch_receipt("android-arm64", "speed", source=repo)
            self.assertEqual(len(receipt), 1)
            self.assertEqual(receipt[0]["status"], "fixed-upstream")
            with source.open("a") as modified:
                modified.write("// unrecorded edit\n")
            with self.assertRaises(ValueError):
                verify_source_patch(repo, "android-arm64", "speed")

    def test_system_runtime_needs_no_d8_or_chromium_archives(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "libv8_runtime.a"
            flags = root / "driver-flags.txt"
            subprocess.run(
                [sys.executable, ROOT / "scripts/package-runtime.py", root, root / "missing-d8-link",
                 root / "missing-ar", output, flags, "android-arm64", "--system-runtime"],
                check=True,
            )
            self.assertFalse(output.exists())
            self.assertEqual(flags.read_text(), "")


class MagmaBuiltinsPgoTest(unittest.TestCase):
    version = Version(VERSION, "a" * 40, "b" * 40)

    def profile(self, root, pc):
        compression = "1" if pc == "on" else "0"
        baseline = baseline_gn_arguments("android-arm64", compression, root)
        profile = profile_path(root, self.version, pc)
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text("builtin_hash,ExampleBuiltin,456\n", encoding="utf-8")
        lock = profile_identity(self.version, pc) | {
            "sha256": file_digest(profile),
            "configurations": {
                "speed": {"configSha256": configuration_digest(baseline), "androidSnapshot": "passed",
                          "reorderedBuiltins": 57},
            },
        }
        write_json(profile.with_suffix(".lock.json"), lock)
        return profile

    def config(self, root, pc="on", **kwargs):
        options = {"version": self.version, "profiles": root} | kwargs
        return build_configuration("android-arm64", "1" if pc == "on" else "0", root, **options)

    def test_each_pc_selects_its_verified_profile_with_an_absolute_path(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for pc in ("on", "off"):
                profile = self.profile(root, pc)
                args, pgo = self.config(root, pc)
                self.assertEqual(profile.relative_to(root).as_posix(), f"15.9/arm64-pc-{pc}.profile")
                self.assertEqual(args.count("v8_enable_builtins_optimization = true"), 1)
                self.assertIn(f'v8_builtins_profiling_log_file = "{profile.resolve()}"', args)
                self.assertIn("v8_enable_sandbox = false", args)
                self.assertEqual((pgo["status"], pgo["sha256"]), ("enabled", file_digest(profile)))

    def test_missing_profile_off_and_stale_version_generate_a_disabled_configuration(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output, pgo = self.config(root)
            self.assertIn("v8_enable_builtins_optimization = false", output)
            self.assertEqual(pgo["status"], "missing")
            profile = self.profile(root, "on")
            for options, expected in (
                ({"builtins_pgo": "off"}, "disabled"),
                ({"version": Version("15.9.128.63", "c" * 40, "b" * 40)}, "version-or-target-mismatch"),
                ({"version": Version(VERSION, "a" * 40, "c" * 40)}, "version-or-target-mismatch"),
                ({"arm64_opt_mode": "size"}, "configuration-mismatch"),
            ):
                with self.subTest(expected=expected, options=options):
                    output, pgo = self.config(root, **options)
                    self.assertFalse(pgo["enabled"])
                    self.assertEqual(pgo["status"], expected)
                    self.assertIn("v8_enable_builtins_optimization = false", output)
                    self.assertNotIn("v8_builtins_profiling_log_file", output)
            profile.unlink()
            self.assertEqual(self.config(root)[1]["status"], "missing")

    def test_profile_checksum_and_snapshot_receipt_fail_closed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            profile = self.profile(root, "on")
            profile.write_text("tampered profile\n", encoding="utf-8")
            args, receipt = self.config(root)
            self.assertEqual(receipt["status"], "checksum-mismatch")
            self.assertNotIn("v8_builtins_profiling_log_file", args)
            profile = self.profile(root, "on")
            lock_path = profile.with_suffix(".lock.json")
            lock = json.loads(lock_path.read_text())
            lock["configurations"]["speed"]["reorderedBuiltins"] = 0
            write_json(lock_path, lock)
            self.assertEqual(self.config(root)[1]["status"], "unverified")
            lock_path.unlink()
            self.assertEqual(self.config(root)[1]["status"], "missing-lock")

    def test_sdk_receipt_is_checked_against_the_effective_snapshot_flags(self):
        args = 'v8_enable_builtins_optimization = true\nv8_builtins_profiling_log_file = "/tmp/test.profile"\n'
        args += "v8_enable_builtins_profiling = false\nv8_enable_builtins_reordering = true\n"
        validate_pgo_gn(gn_listing(args, "android-arm64"), {"enabled": True})
        with self.assertRaisesRegex(ValueError, "disagree"):
            validate_pgo_gn(gn_listing(args, "android-arm64"), {"enabled": False})
        with self.assertRaisesRegex(ValueError, "disagree"):
            validate_pgo_gn(gn_listing(args.replace("reordering = true", "reordering = false"), "android-arm64"),
                            {"enabled": True})

    def test_profile_stats_and_c3_order_must_prove_a_real_change(self):
        self.assertEqual(c3_reordered(["one", "two", "three"], ["three", "two", "one"]), 2)
        with self.assertRaisesRegex(ValueError, "different sets"):
            c3_reordered(["one", "two"], ["one", "three"])
        with self.assertRaisesRegex(ValueError, "did not apply C3"):
            c3_reordered(["one", "two"], ["one", "two"])
        with TemporaryDirectory() as directory:
            profile = Path(directory) / "test.profile"
            profile.write_text("builtin_hash,Test,123\n")
            with self.assertRaisesRegex(ValueError, "no usable builtin profile"):
                profile_stats(profile)
            with profile.open("a") as stream:
                stream.write("builtin_count,Test,500\nblock_count,Test,0,500\nblock_hint,Test,0,1,1\n")
            self.assertEqual(list(profile_stats(profile).values()), [1, 1, 1, 1])


class MagmaBundleTest(unittest.TestCase):
    def package(self, root, target, pc, *, mode="speed", historical=False, mac_bytes=None, pgo=None,
                production_tiers="passed"):
        package = root / target
        for directory in ("lib", "include", "licenses/third_party/example"):
            (package / directory).mkdir(parents=True)
        library = package / "lib/libv8_monolith.a"
        library.write_bytes(mac_bytes if target == "macos-arm64" and mac_bytes else target.encode())
        (package / "include/v8.h").write_text("Public V8 interface\n")
        (package / "include/v8-gn.h").write_text(f"// {target}, pc={pc}\n")
        for name in ("linked-inputs.txt", "dependency-revisions.txt"):
            (package / name).write_text(target + "\n")
        pointer_compression = str(int(pc))
        args = gn_arguments(target, pointer_compression, root, mode)
        (package / "args.gn").write_text(args)
        effective = gn_listing(args, target)
        (package / "args.full.txt").write_text(effective)
        (package / "licenses/LICENSE").write_text("V8 notice\n")
        license_file = "licenses/third_party/example/LICENSE"
        (package / license_file).write_text("Original Example notice\n")
        write_json(package / "linked-third-party-licenses.json", {
            "v8": {"licenses/LICENSE": file_digest(package / "licenses/LICENSE")},
            "components": {"third_party/example": {
                "inputs": ["third_party/example/source.cc"],
                "licenseFiles": {license_file: file_digest(package / license_file)},
            }},
        })
        android = target.startswith("android-")
        variant = ({"arm64OptMode": mode, "v8OptimizationFlag": "-Os" if mode == "size" else "-O2"}
                   if target == "android-arm64" and not historical else {})
        if target == "android-arm64" and pgo is not None:
            variant["builtinsPgo"] = pgo
        elf = {}
        if android:
            machine = "AArch64" if target == "android-arm64" else "ARM"
            report = elf_report(machine)
            (package / "consumer-link-elf.txt").write_text(report)
            if not historical:
                elf = check_magma_elf(report, machine) | {"strippedSharedObjectBytes": 30_000_000}
        mac_smoke = {"productionTiers": production_tiers} if not android and not historical and production_tiers else {}
        write_json(package / "consumer-link.json", {
            "status": "passed", "pointerCompression": pc, "archiveBytes": library.stat().st_size,
            "linkedThirdPartyCount": 1,
            "mode": "android-shared-link" if android else "macos-native-js-wasm",
            "ndkVersion": NDK_VERSION, "androidApi": ANDROID_API,
            "pageSize": 16384 if target == "android-arm64" else 4096,
            **variant, **elf, **mac_smoke,
        })
        write_json(package / "BUILD_INFO.json", {
            "profile": "magma", "target": target, "abis": [TARGETS[target]], "pointerCompression": pc,
            "sourceRepository": V8_REPOSITORY, "sourceFetchRepository": V8_REPOSITORY,
            "depotToolsRepository": DEPOT_REPOSITORY, "sourceTag": VERSION,
            "sourceRevision": "a" * 40, "depotToolsRevision": "b" * 40, "depsSha256": "c" * 64,
            "clang": "clang version 24", "ninja": "1.12.1", "gn": "2500",
            "compatibilityNotes": [], **variant,
            "effectiveArgs": validate_gn(effective, target, pointer_compression, mode, historical=historical),
            **({} if historical else {"sourcePatches": source_patch_receipt(target, mode)}),
        })
        return package

    def test_lock_maps_abi_specific_headers_and_original_notices(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            a64 = self.package(root, "android-arm64", True)
            a32 = self.package(root, "android-arm", False)
            mac = self.package(root, "macos-arm64", True)
            destination = root / "bundle"
            assemble([a64, a32, mac], destination, "on", TARGETS)
            lock = json.loads((destination / "prebuilts.lock.json").read_text())
            data = json.loads((destination / "BUILD_INFO.json").read_text())
            self.assertEqual(lock["sourceKind"], "official-source")
            self.assertEqual(lock["sourceTag"], lock["upstreamVersion"])
            self.assertEqual(data["depsSha256"], lock["depsSha256"])
            self.assertEqual(set(lock["components"]), {*TARGETS, "android-include", "macos-include"})
            one = "android/arm64-v8a/include/v8-gn.h"
            two = "android/armeabi-v7a/include/v8-gn.h"
            self.assertNotEqual(file_digest(destination / one), file_digest(destination / two))
            self.assertEqual(lock["components"]["android-arm64"]["files"][one], file_digest(destination / one))
            self.assertEqual(lock["components"]["android-arm"]["files"][two], file_digest(destination / two))
            self.assertFalse((destination / "android/include/v8-gn.h").exists())
            self.assertEqual(header_tree(destination / "android/include")["count"], 1)
            source_notice = (destination / NOTICE / "SOURCE.txt").read_text()
            self.assertIn(TURBOLEV_PATCH.as_posix(), source_notice)
            self.assertNotIn(ANDROID_ARM64_SIZE_PATCH.as_posix(), source_notice)
            notices = data["licenseFiles"]
            self.assertIn((NOTICE / "third_party/example/LICENSE").as_posix(), notices)
            self.assertTrue((destination / "macos/arm64/include/v8-gn.h").is_file())
            (destination / one).write_text("Tampered")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                verify_bundle(destination)

    def test_missing_license_blocks_packaging_and_assembly(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = self.package(root, "android-arm64", True)
            (package / "licenses/third_party/example/LICENSE").unlink()
            with self.assertRaisesRegex(ValueError, "LICENSE"):
                assemble([package], root / "bundle", "on")
            (root / "LICENSE").write_text("V8 notice")
            (root / "empty-package").mkdir()
            with self.assertRaisesRegex(ValueError, "Linked third-party component.*LICENSE"):
                copy_licenses(root, root / "empty-package", {Path("third_party/example"): {
                    Path("third_party/example/impl.cc"),
                }})

    def test_size_bundle_uses_same_consumer_directory_and_records_mode(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            a64 = self.package(root, "android-arm64", True, mode="size")
            a32 = self.package(root, "android-arm", False, mode="speed")
            mac = self.package(root, "macos-arm64", True, mode="speed")
            with self.assertRaisesRegex(ValueError, "size patch|optimization mode"):
                assemble([a64], root / "incorrect", "on")
            output = root / "size"
            assemble([a64, a32, mac], output, "on", TARGETS, arm64_opt_mode="size")
            self.assertTrue((output / "android/arm64-v8a/include/v8-gn.h").is_file())
            info = json.loads((output / "BUILD_INFO.json").read_text())
            self.assertEqual(info["targets"]["android-arm64"]["arm64OptMode"], "size")
            self.assertEqual(info["targets"]["android-arm64"]["v8OptimizationFlag"], "-Os")
            self.assertEqual([entry["path"] for entry in info["sourcePatches"]],
                             [ANDROID_ARM64_SIZE_PATCH.as_posix(), TURBOLEV_PATCH.as_posix()])
            self.assertEqual([entry["path"] for entry in info["targets"]["macos-arm64"]["sourcePatches"]],
                             [TURBOLEV_PATCH.as_posix()])
            source_notice = (output / NOTICE / "SOURCE.txt").read_text()
            self.assertIn(ANDROID_ARM64_SIZE_PATCH.as_posix(), source_notice)

    def test_pgo_control_bundle_keeps_its_receipt_and_cannot_enter_standard_assembly(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = self.package(root, "android-arm64", False)
            pgo = {"requested": "off", "status": "disabled", "enabled": False}
            for name in ("BUILD_INFO.json", "consumer-link.json"):
                path = package / name
                write_json(path, json.loads(path.read_text()) | {"builtinsPgo": pgo})
            with self.assertRaisesRegex(ValueError, "requested builtins PGO mode"):
                assemble([package], root / "standard", "off")
            assemble([package], root / "control", "off", builtins_pgo="off")
            data = json.loads((root / "control" / "BUILD_INFO.json").read_text())
            self.assertEqual(data["targets"]["android-arm64"]["builtinsPgo"], pgo)

    def test_bundle_sha_is_independent_of_target_package_order(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = [self.package(root, target, False) for target in TARGETS]
            archives = []
            for index, packages in enumerate((inputs, list(reversed(inputs)))):
                stage = root / f"bundle-{index}"
                assemble(packages, stage, "off", TARGETS)
                archive = root / f"bundle-{index}.tar.gz"
                write_tar_gz(stage, archive, "sdk")
                archives.append(file_digest(archive))
            self.assertEqual(*archives)

    def release_bundles(self, root, pcs=("on", "off"), *, historical=False, mac_bytes=None, pgo=None,
                        production_tiers="passed"):
        bundles = root / "bundles"
        for pc in pcs:
            inputs = root / ("inputs-" + pc)
            packages = [
                self.package(inputs, target, pc == "on" and target != "android-arm",
                             historical=historical, mac_bytes=mac_bytes, pgo=pgo,
                             production_tiers=production_tiers)
                for target in TARGETS
            ]
            stage = root / ("bundle-" + pc)
            assemble(packages, stage, pc, TARGETS)
            name = f"{TAG}-pc-{pc}"
            output = bundles / f"magma-pc-{pc}"
            output.mkdir(parents=True)
            archive = output / f"{name}.tar.gz"
            write_tar_gz(stage, archive, name)
            (output / f"{name}.sha256").write_text(f"{file_digest(archive)}  {archive.name}\n")
        return bundles

    def release(self, digests, *, draft, body=None, tag=TAG):
        return {
            "draft": draft, "prerelease": False, "body": body if body is not None else release_notes(VERSION),
            "html_url": f"https://github.com/{REPOSITORY}/releases/tag/{tag}",
            "assets": [{"name": name, "digest": "sha256:" + digest, "size": 1, "state": "uploaded"}
                       for name, digest in digests.items()],
        }

    def test_single_bundle_cannot_reach_publication(self):
        with TemporaryDirectory() as directory:
            bundles = self.release_bundles(Path(directory), pcs=("on",))
            with patch("publish_magma.find_release") as lookup:
                with self.assertRaisesRegex(ValueError, "one full PC-on and one full PC-off"):
                    publish(REPOSITORY, VERSION, bundles, "d" * 40)
                lookup.assert_not_called()

    def test_publish_requires_macos_production_tiers_smoke_check(self):
        with TemporaryDirectory() as directory:
            bundles = self.release_bundles(Path(directory), production_tiers=None)
            with self.assertRaisesRegex(ValueError, "production-tiers"):
                bundle_pair(bundles, VERSION)

    def test_publish_uses_a_draft_until_github_reports_both_pairs_of_digests(self):
        with TemporaryDirectory() as directory:
            pgo = {"requested": "auto", "status": "enabled", "enabled": True,
                   "profile": "profiles/magma/15.9/arm64-pc-on.profile", "sha256": "e" * 64,
                   "configSha256": "f" * 64, "reorderedBuiltins": 2206}
            bundles = self.release_bundles(Path(directory), pgo=pgo)
            _, digests, report = bundle_pair(bundles, VERSION)
            expected_notes = release_notes(VERSION, summary=report["summary"])
            draft = self.release(digests, draft=True, body=expected_notes)
            published = self.release(digests, draft=False, body=expected_notes)
            seen_notes = []

            def gh(repository, command, tag, *args):
                self.assertEqual((repository, tag), (REPOSITORY, TAG))
                seen_notes.append(Path(args[args.index("--notes-file") + 1]).read_text())

            with patch("publish_magma.gh_release", side_effect=gh) as cli, \
                    patch("publish_magma.github", return_value=[]), patch("publish_magma.sleep"), \
                    patch("publish_magma.find_release", side_effect=[None, None, draft, published]):
                publish(REPOSITORY, VERSION, bundles, "d" * 40)
            create, edit = (call.args for call in cli.call_args_list)
            self.assertEqual((create[1], edit[1]), ("create", "edit"))
            self.assertIn("--draft", create)
            self.assertIn("--draft=false", edit)
            self.assertIn("--latest=false", create)
            self.assertEqual(seen_notes, [expected_notes] * 2)
            self.assertEqual([line.split("`", 1)[0].strip() for line in seen_notes[0].split("\n\n")[:3]],
                             ["**V8 版本**", "**支持的 ABI** Android", "**NDK/API** Android NDK"])
            self.assertIn("Builtins PGO", seen_notes[0])
            self.assertIn("2206", seen_notes[0])
            self.assertIn("30,000,000", seen_notes[0])
            self.assertIn(TURBOLEV_PATCH.as_posix(), seen_notes[0])
            self.assertNotIn("Actions", seen_notes[0])

    def test_publish_supports_release_revision_and_rejects_invalid_revision(self):
        self.assertEqual(release_tag(VERSION), TAG)
        self.assertEqual(release_tag(VERSION, "2"), f"{TAG}.2")
        with TemporaryDirectory() as directory:
            bundles = self.release_bundles(Path(directory))
            with patch("publish_magma.find_release") as lookup:
                with self.assertRaisesRegex(ValueError, "release_revision"):
                    publish(REPOSITORY, VERSION, bundles, "d" * 40, revision="v2")
                lookup.assert_not_called()

            _, digests, report = bundle_pair(bundles, VERSION)
            rev_tag = f"{TAG}.2"
            expected_notes = release_notes(VERSION, revision="2", summary=report["summary"])
            draft = self.release(digests, draft=True, body=expected_notes, tag=rev_tag)
            published = self.release(digests, draft=False, body=expected_notes, tag=rev_tag)
            with patch("publish_magma.gh_release") as cli, \
                    patch("publish_magma.github", return_value=[]), patch("publish_magma.sleep"), \
                    patch("publish_magma.find_release", side_effect=[None, None, draft, published]):
                publish(REPOSITORY, VERSION, bundles, "d" * 40, revision="2")
            create = cli.call_args_list[0].args
            self.assertEqual(create[2], rev_tag)
            self.assertIn(f"Magma V8 {VERSION} (rev 2)", create)
            self.assertIn("修订 `2`", expected_notes)

    def test_complete_release_is_reused_only_when_configuration_matches(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            pgo_on = {"requested": "auto", "status": "enabled", "enabled": True,
                      "profile": "profiles/magma/15.9/arm64-pc-on.profile", "sha256": "e" * 64,
                      "configSha256": "f" * 64, "reorderedBuiltins": 2206}
            pgo_off = {"requested": "auto", "status": "missing", "enabled": False}
            original = self.release_bundles(root / "original", pgo=pgo_on)
            identical_rebuild = self.release_bundles(root / "rebuild", mac_bytes=b"rebuilt macOS V8", pgo=pgo_on)
            assets, digests, orig_report = bundle_pair(original, VERSION)
            _, rebuilt, _ = bundle_pair(identical_rebuild, VERSION)
            self.assertNotEqual(rebuilt, digests)

            def gh_copy(source_assets):
                def _gh(repository, command, tag, *args):
                    self.assertEqual((repository, command, tag), (REPOSITORY, "download", TAG))
                    destination = Path(args[args.index("--dir") + 1])
                    for name, path in source_assets.items():
                        shutil.copyfile(path, destination / name)
                return _gh

            orig_notes = release_notes(VERSION, summary=orig_report["summary"])
            with patch("publish_magma.find_release", return_value=self.release(digests, draft=False, body=orig_notes)), \
                    patch("publish_magma.gh_release", side_effect=gh_copy(assets)) as cli:
                publish(REPOSITORY, VERSION, identical_rebuild, "d" * 40)
            cli.assert_called_once()

            # A historical pre-hardening release or a release with a different PGO profile must NOT be silently reused.
            historical = self.release_bundles(root / "historical", historical=True)
            no_pgo = self.release_bundles(root / "no-pgo", pgo=pgo_off)
            with self.assertRaisesRegex(ValueError, "standard Android ARM64 speed bundle"):
                bundle_pair(historical, VERSION)
            for label, stale_bundles in (("historical", historical), ("different-pgo", no_pgo)):
                with self.subTest(label=label):
                    stale_assets, stale_digests, _ = bundle_pair(stale_bundles, VERSION, published=True)
                    with patch("publish_magma.find_release", return_value=self.release(stale_digests, draft=False)), \
                            patch("publish_magma.gh_release", side_effect=gh_copy(stale_assets)):
                        with self.assertRaisesRegex(ValueError, "release_revision=2"):
                            publish(REPOSITORY, VERSION, identical_rebuild, "d" * 40)


class ElfAlignmentTest(unittest.TestCase):
    def test_require_both_load_and_relro(self):
        template = (
            "Machine: AArch64\n"
            "  LOAD 0x000000 0x000000 0x000000 0x028000 0x028000 R E 0x4000\n"
            "  GNU_RELRO 0x028000 0x02c000 0x02c000 0x001000 {size} R 0x1\n"
        )
        result = check_elf(template.format(size="0x004000"), "AArch64", 16384)
        self.assertEqual(result["gnuRelro"][0]["endAddress"], 0x30000)
        with self.assertRaisesRegex(ValueError, "GNU_RELRO"):
            check_elf(template.format(size="0x002000"), "AArch64", 16384)
        with self.assertRaisesRegex(ValueError, "PT_LOAD"):
            check_elf(template.format(size="0x004000").replace("0x4000", "0x1000"), "AArch64", 16384)

    def test_magma_reports_unwind_and_sizes_for_both_abis(self):
        for machine, unwind in (("AArch64", ".eh_frame"), ("ARM", ".ARM.exidx")):
            with self.subTest(machine=machine):
                report = elf_report(machine)
                result = check_magma_elf(report, machine)
                self.assertEqual(result["sectionBytes"], {".text": 0xabc, ".rodata": 16, unwind: 32})
                self.assertEqual(result["dynamicExports"], ["magma_v8_smoke"])
                for bad in (report.replace(unwind, ".other"), report.replace("000020 00", "000000 00")):
                    with self.assertRaisesRegex(ValueError, re.escape(unwind)):
                        check_magma_elf(bad, machine)

    def test_magma_rejects_missing_probe_or_unexpected_visible_symbols(self):
        report = elf_report("AArch64")
        for altered in (
            report.replace("magma_v8_smoke", "missing"),
            report.replace("FUNC GLOBAL DEFAULT 10", "FUNC WEAK DEFAULT 10"),
            report + "  4: 000042 32 FUNC GLOBAL DEFAULT 10 _ZN2v82V810InitializeEv\n",
            report + "  4: 000042 32 OBJECT WEAK PROTECTED 8 _ZN15partition_alloc8testDataE\n",
        ):
            with self.assertRaisesRegex(ValueError, "Expected only magma_v8_smoke"):
                check_magma_elf(altered, "AArch64")

    def test_magma_rejects_c_and_cxx_allocator_interceptors(self):
        report = elf_report("AArch64")
        for symbol in ("malloc", "free", "calloc", "realloc", "_Znwm", "_Znaj", "_ZdlPv", "_ZdaPvm",
                       "aligned_alloc", "posix_memalign"):
            with self.subTest(symbol=symbol), self.assertRaisesRegex(ValueError, f"interceptor.*{symbol}"):
                check_magma_elf(report + f"  4: 000042 32 FUNC WEAK DEFAULT 10 {symbol}@@LIBC\n", "AArch64")


class MagmaArchiveTest(unittest.TestCase):
    def test_tar_sha_is_stable_across_file_order_timestamps_and_output_names(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            digests = []
            for index, names in enumerate((["z", "lib/a", "lib/long/" + "a" * 150],
                                           ["lib/long/" + "a" * 150, "lib/a", "z"])):
                stage = root / f"stage-{index}"
                for relative in names:
                    path = stage / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(relative)
                    path.chmod(0o600 if index == 0 else 0o644)
                for path in (stage, *stage.rglob("*")):
                    os.utime(path, (1000 + index, 2000 + index))
                archive = root / f"out-{index}.tar.gz"
                write_tar_gz(stage, archive, "sdk")
                digests.append(file_digest(archive))
                self.assertEqual(archive.read_bytes()[4:8], b"\0" * 4)
                with tarfile.open(archive, "r:gz") as stream:
                    self.assertEqual(stream.getnames(), sorted(stream.getnames()))
                    for member in stream:
                        self.assertEqual((member.mtime, member.uid, member.gid, member.uname, member.gname),
                                         (0, 0, 0, "", ""))
            self.assertEqual(*digests)


class MagmaUpdateCheckTest(unittest.TestCase):
    def test_update_comparison_uses_numeric_patches_and_v8_branch(self):
        locked = Version("15.9.128.62", "a" * 40, "b" * 40)
        for available, expected in (
            ("15.9.128.52", None), ("15.9.128.62", None), ("15.9.128.103", "同分支稳定补丁"),
            ("15.9.129", "新版稳定 V8"), ("15.10.3", "新版稳定 V8"), ("15.8.999.999", None),
        ):
            with self.subTest(available=available):
                self.assertEqual(update_kind(locked, Version(available, "c" * 40, "d" * 40)), expected)

    def test_issue_is_created_once_and_edited_as_the_stable_version_changes(self):
        body = f"{MARKER}\n\nUpdate\n"
        label_missing = HTTPError("https://api.github.com/", 404, "missing", None, None)
        self.addCleanup(label_missing.close)
        with patch("check_magma_v8_updates.github", side_effect=[label_missing, []]), \
                patch("check_magma_v8_updates.write_issue_api") as write:
            upsert_issue(REPOSITORY, body)
            create_label, create_issue = [call.args for call in write.call_args_list]
            self.assertEqual(create_label[:2], ("POST", f"repos/{REPOSITORY}/labels"))
            self.assertEqual(create_issue, ("POST", f"repos/{REPOSITORY}/issues",
                                            {"title": TITLE, "body": body, "labels": [LABEL]}))
        issue = {"number": 12, "title": TITLE, "body": body}
        with patch("check_magma_v8_updates.github", side_effect=[{}, [issue], {}, [issue]]), \
                patch("check_magma_v8_updates.write_issue_api") as write:
            upsert_issue(REPOSITORY, body)
            upsert_issue(REPOSITORY, body + "New patch\n")
            write.assert_called_once_with("PATCH", f"repos/{REPOSITORY}/issues/12",
                                          {"title": TITLE, "body": body + "New patch\n"})


if __name__ == "__main__":
    unittest.main()
