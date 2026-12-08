import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import v8_release
import v8_version


REPO = "example/v8-build"
VERSION = v8_version.Version("15.9.128.63", "a" * 40, "b" * 40)
ARCHIVE_DIGEST = "c" * 64


def release_with(missing=(), draft=False):
    names = {target: v8_release.archive_name(VERSION, target) for target in v8_release.TARGETS}
    assets = {name: ARCHIVE_DIGEST for target, name in names.items() if target not in missing}
    assets["SHA256SUMS"] = v8_release.manifest_digest(assets)
    return v8_release.ReleaseState(
        f"v8-{VERSION.version}", {"id": 10, "draft": draft, "prerelease": False}, names, assets,
    )


def legacy_release(names):
    archives = {name: ARCHIVE_DIGEST for name in names}
    assets = {**archives, "SHA256SUMS": v8_release.manifest_digest(archives)}
    return {
        "draft": False,
        "prerelease": False,
        "body": f"{v8_version.V8_URL}/commit/{VERSION.revision}",
        "assets": [
            {"name": name, "digest": f"sha256:{digest}", "state": "uploaded", "size": 1}
            for name, digest in assets.items()
        ],
    }


class VersionSelectionTest(unittest.TestCase):
    def upstream(self, url):
        if "?format=JSON" in url:
            self.assertTrue(url.endswith("/+/refs/branch-heads/15.9?format=JSON"))
            return b")]}'\n" + json.dumps({"commit": VERSION.revision}).encode()
        if url.endswith("/include/v8-version.h"):
            return (
                b"#define V8_MAJOR_VERSION 15\n#define V8_MINOR_VERSION 9\n"
                b"#define V8_BUILD_NUMBER 128\n#define V8_PATCH_LEVEL 63\n"
                b"#define V8_IS_CANDIDATE_VERSION 0\n"
            )
        if url.endswith("/DEPS"):
            return (
                "'third_party/depot_tools': Var('chromium_url') + "
                f"'/chromium/tools/depot_tools.git' + '@' + '{VERSION.depot_tools}',"
            ).encode()
        self.fail(f"Unexpected upstream URL: {url}")

    def test_series_selectors_use_the_same_maintenance_branch(self):
        with patch.object(v8_version, "fetch", side_effect=self.upstream), \
                patch.object(v8_version, "tag_revision", return_value=VERSION.revision) as tag:
            self.assertEqual(v8_version.resolve("15.9"), VERSION)
            self.assertEqual(v8_version.resolve("15.9.128"), VERSION)
            self.assertEqual(v8_version.resolve("15.9.128.63"), VERSION)
            self.assertEqual([call.args for call in tag.call_args_list], [(VERSION.version,)] * 3)

    def test_other_build_number_does_not_use_a_different_series(self):
        with patch.object(v8_version, "fetch", side_effect=self.upstream):
            with self.assertRaisesRegex(ValueError, "outside 15.9.127"):
                v8_version.resolve("15.9.127")


class ReleasePlanTest(unittest.TestCase):
    def test_complete_release_skips_builds_and_archive_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            state = release_with()
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": ""}), \
                    patch.object(v8_release, "release_state", return_value=state), \
                    patch.object(v8_release, "latest_release", return_value={"id": 10}), \
                    patch.object(v8_release, "github") as github:
                v8_release.plan(REPO, "main", VERSION, "", True)
                github.assert_not_called()
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["targets"], "[]")
        self.assertEqual(values["publish"], "false")

    def test_split_releases_satisfy_all_targets_without_compiling(self):
        state = release_with(missing=v8_release.TARGETS)
        state.release = None
        sdk = legacy_release(name for target, name in state.names.items() if target not in v8_release.ANDROID_TARGETS)
        android = legacy_release(state.names[target] for target in v8_release.ANDROID_TARGETS)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": ""}), \
                    patch.object(v8_release, "release_state", return_value=state), \
                    patch.object(v8_release, "find_release", side_effect=[sdk, android]) as lookup, \
                    patch.object(v8_release, "github") as github:
                v8_release.plan(REPO, "main", VERSION, "", True)
                github.assert_not_called()
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["targets"], "[]")
        self.assertEqual(values["publish"], "true")
        self.assertEqual(set(json.loads(values["sources"])), set(v8_release.TARGETS))
        self.assertEqual([call.args[1] for call in lookup.call_args_list],
                         [f"v8-{VERSION.version}-sdk", f"v8-{VERSION.version}-android"])

    def test_legacy_release_requires_matching_manifest(self):
        name = v8_release.archive_name(VERSION, "windows-x64")
        release = legacy_release([name])
        release["assets"][-1]["digest"] = "sha256:" + "d" * 64
        with patch.object(v8_release, "find_release", side_effect=[release, None, None]):
            self.assertEqual(v8_release.legacy_sources(REPO, VERSION, ["windows-x64"]), {})

    def test_invalid_archive_falls_through_to_another_verified_artifact(self):
        target = "windows-x64"
        stem = v8_release.archive_name(VERSION, target).removesuffix(".tar.gz")
        artifacts = [
            {"id": index, "name": stem, "expired": False, "workflow_run": {"id": 10}}
            for index in (1, 2)
        ]
        run = {
            "path": ".github/workflows/build-target.yml", "event": "workflow_dispatch",
            "status": "completed", "head_branch": "main", "head_repository": {"full_name": REPO},
        }
        with patch.object(v8_release, "find_release", return_value=None), \
                patch.object(v8_release, "github", side_effect=[{"artifacts": artifacts}, run]), \
                patch.object(v8_release, "download_archive") as download, \
                patch.object(v8_release, "verify_built_archive", side_effect=[ValueError("wrong V8"), "ok"]):
            reuse = v8_release.reusable_sources(REPO, "main", VERSION, [target], "")
        self.assertEqual(reuse, {target: {"artifact": 2}})
        self.assertEqual([call.args[1] for call in download.call_args_list], [1, 2])


class PublicationTest(unittest.TestCase):
    def test_one_missing_target_keeps_release_staged(self):
        state = release_with(missing=("windows-arm64",), draft=True)
        with patch.object(v8_release, "release_state", return_value=state), \
                patch.object(v8_release, "stage_release", return_value=state.release), \
                patch.object(v8_release, "gh_release") as release_command:
            with self.assertRaisesRegex(ValueError, "All targets must be available"):
                v8_release.publish(REPO, VERSION, Path("dist"), {}, False, True)
            release_command.assert_not_called()

    def test_single_manifest_covers_every_target_before_promotion(self):
        state = release_with(draft=True)
        del state.assets["SHA256SUMS"]
        state.release["assets"] = []
        calls = []

        def upload_or_promote(repo, subcommand, tag, *args):
            calls.append((subcommand, tag))
            self.assertEqual(tag, state.tag)
            if subcommand == "upload":
                path = Path(args[0])
                self.assertEqual(path.read_bytes(), v8_release.checksums(state.archives()))
                state.release["assets"] = [
                    {"name": name, "digest": f"sha256:{digest}", "state": "uploaded", "size": 1}
                    for name, digest in state.assets.items()
                ]
                state.release["assets"].append({
                    "name": "SHA256SUMS", "digest": f"sha256:{v8_release.manifest_digest(state.archives())}",
                    "state": "uploaded", "size": path.stat().st_size,
                })
            else:
                state.release["draft"] = False

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(v8_release, "release_state", return_value=state), \
                patch.object(v8_release, "find_release", return_value=state.release), \
                patch.object(v8_release, "gh_release", side_effect=upload_or_promote):
            v8_release.publish(REPO, VERSION, Path(directory), {}, False, True)
        self.assertEqual(calls, [("upload", state.tag), ("edit", state.tag)])


if __name__ == "__main__":
    unittest.main()
