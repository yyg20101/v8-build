import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from assemble_magma_bundle import NOTICE, assemble, header_tree, verify_bundle
from check_android_elf import check_elf
from magma_config import DEPOT_REPOSITORY, ROOT, TARGETS, V8_REPOSITORY, gn_arguments, matrix, validate_gn
from magma_provenance import copy_licenses, file_digest, write_json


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
                        listing = "\n\n".join(f"{name}\n    Current value = {value}" for name, value in entries)
                        effective = validate_gn(listing, target, pc)
                        self.assertEqual(effective["v8_enable_pointer_compression"], pc == "1" and target != "android-arm")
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

    def test_both_shares_a_single_32_bit_build(self):
        builds, flavors = matrix("android-arm64,android-arm,macos-arm64", "both")
        self.assertEqual(flavors, ["on", "off"])
        self.assertEqual(len(builds), 5)
        self.assertEqual([row["pc"] for row in builds if row["target"] == "android-arm"], ["off"])
        with self.assertRaisesRegex(ValueError, "distinct targets"):
            matrix("android-arm,android-arm", "true")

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


class MagmaBundleTest(unittest.TestCase):
    def package(self, root, target, pc):
        package = root / target
        for directory in ("lib", "include", "licenses/third_party/example"):
            (package / directory).mkdir(parents=True)
        library = package / "lib/libv8_monolith.a"
        library.write_bytes(target.encode())
        (package / "include/v8.h").write_text("Public V8 interface\n")
        (package / "include/v8-gn.h").write_text(f"// {target}, pc={pc}\n")
        for name in ("args.gn", "args.full.txt", "linked-inputs.txt", "consumer-link-elf.txt", "dependency-revisions.txt"):
            (package / name).write_text(target + "\n")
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
        write_json(package / "consumer-link.json", {
            "status": "passed", "pointerCompression": pc, "archiveBytes": library.stat().st_size,
            "linkedThirdPartyCount": 1,
        })
        write_json(package / "BUILD_INFO.json", {
            "profile": "magma", "target": target, "abis": [TARGETS[target]], "pointerCompression": pc,
            "sourceRepository": V8_REPOSITORY, "sourceFetchRepository": V8_REPOSITORY,
            "depotToolsRepository": DEPOT_REPOSITORY, "sourceTag": "15.9.128.62",
            "sourceRevision": "a" * 40, "depotToolsRevision": "b" * 40, "depsSha256": "c" * 64,
            "clang": "clang version 24", "ninja": "1.12.1", "gn": "2500",
            "compatibilityNotes": [], "effectiveArgs": {},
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
            self.assertTrue((destination / NOTICE / "SOURCE.txt").is_file())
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


if __name__ == "__main__":
    unittest.main()
