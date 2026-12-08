"""Plan, verify, and publish all SDKs for one V8 release."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError

from v8_version import V8_URL, Version, github, resolve


ANDROID_TARGETS = {
    "android-arm64": "arm64-v8a",
    "android-arm": "armeabi-v7a",
    "android-x86": "x86",
    "android-x64": "x86_64",
}
SDK_PLATFORMS = {
    "Android": (
        tuple(ANDROID_TARGETS),
        "Minimum native API 23. Embedded ICU data. V8 sandbox on ARM64 and x64.",
    ),
    "Linux": (
        ("linux-x64", "linux-x86", "linux-arm64", "linux-arm"),
        "GNU libc. ARMv7 hard-float. External ICU data. V8 sandbox on x64 and ARM64.",
    ),
    "macOS": (
        ("macos-arm64", "macos-x64"),
        "macOS SDK. Embedded ICU data. V8 sandbox enabled.",
    ),
    "iOS": (
        ("ios-arm64", "ios-sim-arm64", "ios-sim-x64"),
        "JITless lite mode with Apple libc++. Pointer compression and WebAssembly disabled.",
    ),
    "Windows": (
        ("windows-x64", "windows-arm64", "windows-x86"),
        "Clang-cl, LLD, and Windows SDK. Embedded ICU data. V8 sandbox on x64 and ARM64.",
    ),
}
TARGETS = tuple(target for targets, _ in SDK_PLATFORMS.values() for target in targets)
LEGACY_SUFFIXES = ("-sdk", "-android", "-android-arm64")
BUILD_WORKFLOWS = {
    ".github/workflows/build-stable.yml",
    ".github/workflows/build-target.yml",
    ".github/workflows/build-android.yml",
    ".github/workflows/build-v8.yml",
}


def find_release(repo, tag):
    try:
        return github(f"repos/{repo}/releases/tags/{tag}")
    except HTTPError as error:
        if error.code != 404:
            raise
    # GitHub's tag endpoint omits drafts, but interrupted uploads can resume them.
    page = 1
    while True:
        releases = github(f"repos/{repo}/releases?per_page=100&page={page}")
        for release in releases:
            if release["tag_name"] == tag:
                return release
        if len(releases) < 100:
            return None
        page += 1


def latest_release(repo):
    try:
        return github(f"repos/{repo}/releases/latest")
    except HTTPError as error:
        if error.code != 404:
            raise
        return None


def asset_digests(release):
    return {
        asset["name"]: asset["digest"].removeprefix("sha256:")
        for asset in (release or {}).get("assets", [])
        if asset["state"] == "uploaded" and asset["size"] > 0
        and re.fullmatch(r"sha256:[0-9a-f]{64}", asset.get("digest") or "")
    }


def checksums(digests):
    return "".join(f"{digest}  {name}\n" for name, digest in sorted(digests.items())).encode()


def manifest_digest(digests):
    return hashlib.sha256(checksums(digests)).hexdigest()


def archive_name(version, target):
    return f"v8-{version.version}-{target}.tar.gz"


def published(release):
    return release is not None and not release["draft"] and not release["prerelease"]


def identifies_revision(release, version):
    return f"{V8_URL}/commit/{version.revision}" in (release["body"] or "")


@dataclass
class ReleaseState:
    tag: str
    release: dict | None
    names: dict
    assets: dict

    def archives(self):
        return {name: self.assets[name] for name in self.names.values() if name in self.assets}

    def missing(self):
        return [target for target, name in self.names.items() if name not in self.assets]

    def complete(self):
        return not self.missing() and self.assets.get("SHA256SUMS") == manifest_digest(self.archives())


def release_state(repo, version):
    tag = f"v8-{version.version}"
    release = find_release(repo, tag)
    if release and not identifies_revision(release, version):
        raise ValueError(f"Release {tag} does not identify V8 commit {version.revision}.")
    names = {target: archive_name(version, target) for target in TARGETS}
    return ReleaseState(tag, release, names, asset_digests(release))


def validate_archive(path, target, version):
    member = f"{path.name.removesuffix('.tar.gz')}/BUILD-INFO.txt"
    with tarfile.open(path, mode="r:gz") as archive:
        metadata = archive.extractfile(member)
        if metadata is None:
            raise ValueError(f"{path.name} does not contain a build metadata file.")
        info = metadata.read().decode().splitlines()
    expected = {
        f"V8_VERSION={version.version}", f"V8_COMMIT={version.revision}",
        f"DEPOT_TOOLS_COMMIT={version.depot_tools}", f"BUILD_TARGET={target}",
    }
    if target in ANDROID_TARGETS:
        expected.add(f"ANDROID_ABI={ANDROID_TARGETS[target]}")
    if not expected.issubset(info):
        raise ValueError(f"{path.name} does not contain the expected build metadata.")
    with path.open("rb") as archive:
        return hashlib.file_digest(archive, "sha256").hexdigest()


def verify_built_archive(path, target, version):
    digest = validate_archive(path, target, version)
    if path.with_name("SHA256SUMS").read_bytes() != checksums({path.name: digest}):
        raise ValueError(f"Checksum verification failed for {path.name}.")
    return digest


def download_archive(repo, artifact_id, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile() as bundle:
        subprocess.run(
            ["gh", "api", f"repos/{repo}/actions/artifacts/{int(artifact_id)}/zip"],
            stdout=bundle, check=True,
        )
        bundle.seek(0)
        with zipfile.ZipFile(bundle) as archive:
            for member in (path.name, "SHA256SUMS"):
                with archive.open(member) as source, path.with_name(member).open("wb") as output:
                    shutil.copyfileobj(source, output)


def legacy_sources(repo, version, missing):
    expected = {archive_name(version, target) for target in TARGETS}
    names = {archive_name(version, target): target for target in missing}
    sources = {}
    for suffix in LEGACY_SUFFIXES:
        if not names:
            break
        tag = f"v8-{version.version}{suffix}"
        release = find_release(repo, tag)
        if not published(release) or not identifies_revision(release, version):
            continue
        assets = asset_digests(release)
        archives = {name: digest for name, digest in assets.items() if name in expected}
        if assets.get("SHA256SUMS") != manifest_digest(archives):
            continue
        for name, digest in archives.items():
            if target := names.pop(name, None):
                sources[target] = {"tag": tag, "digest": digest}
    return sources


def reusable_sources(repo, branch, version, missing, reuse_runs):
    sources = legacy_sources(repo, version, missing)
    missing = [target for target in missing if target not in sources]
    run_ids = list(dict.fromkeys(item.strip() for item in reuse_runs.split(",") if item.strip()))
    if any(not re.fullmatch(r"[1-9][0-9]*", run) for run in run_ids):
        raise ValueError("Expected comma-separated GitHub Actions run IDs.")
    preferred = {}
    for run in run_ids if missing else ():
        artifacts = github(f"repos/{repo}/actions/runs/{run}/artifacts?per_page=100")["artifacts"]
        for artifact in artifacts:
            preferred.setdefault(artifact["name"], []).append((int(run), artifact))
    trusted = {}
    for target in missing:
        name = archive_name(version, target)
        stem = name.removesuffix(".tar.gz")
        candidates = list(preferred.get(stem, []))
        artifacts = github(f"repos/{repo}/actions/artifacts?name={stem}&per_page=10")["artifacts"]
        candidates.extend((a["workflow_run"]["id"], a) for a in artifacts if a.get("workflow_run"))
        checked = set()
        for run_id, artifact in candidates:
            artifact_id = artifact["id"]
            if artifact_id in checked or artifact["expired"] or artifact["name"] != stem:
                continue
            checked.add(artifact_id)
            if run_id not in trusted:
                run = github(f"repos/{repo}/actions/runs/{run_id}")
                trusted[run_id] = (
                    run["path"].split("@", 1)[0] in BUILD_WORKFLOWS
                    and run["event"] in {"schedule", "workflow_dispatch"}
                    and run["status"] == "completed"
                    and run["head_branch"] == branch
                    and (run.get("head_repository") or {}).get("full_name") == repo
                )
            if not trusted[run_id]:
                continue
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / name
                try:
                    download_archive(repo, artifact_id, path)
                    verify_built_archive(path, target, version)
                except (OSError, KeyError, ValueError, tarfile.TarError, zipfile.BadZipFile,
                        subprocess.CalledProcessError) as error:
                    print(f"Cannot reuse Actions artifact {artifact_id} for {target}: {error}")
                    continue
            sources[target] = {"artifact": artifact_id}
            break
    return sources


def plan(repo, branch, version, reuse_runs, follow_stable):
    state = release_state(repo, version)
    missing = state.missing()
    sources = reusable_sources(repo, branch, version, missing, reuse_runs)
    targets = [target for target in missing if target not in sources]
    mark_latest = follow_stable and (
        not published(state.release)
        or (latest_release(repo) or {}).get("id") != state.release["id"]
    )
    publish = mark_latest or not state.complete() or not published(state.release)
    print(f"{state.tag}: {len(state.archives())}/{len(state.names)} archives already uploaded.")
    print(f"Archives to recover: {', '.join(sources) or 'none'}")
    print(f"Targets to compile: {', '.join(targets) or 'none'}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"version={version.version}", file=output)
        print(f"lock={version.lock()}", file=output)
        print(f"targets={json.dumps(targets)}", file=output)
        print(f"sources={json.dumps(sources)}", file=output)
        print(f"publish={str(publish).lower()}", file=output)
        print(f"latest={str(mark_latest).lower()}", file=output)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            print(f"### V8 {version.version}\n", file=output)
            print(f"Commit `{version.revision}`", file=output)
            print(f"\n- Release archives · {len(state.archives())} already available", file=output)
            print(f"- Reuse · {', '.join(sources) or 'none'}", file=output)
            print(f"- Compile · {', '.join(targets) or 'none'}", file=output)


def gh_release(repo, *args):
    subprocess.run(["gh", "release", *args, "--repo", repo], check=True)


def collect_archives(repo, state, version, dist, sources):
    digests = state.archives()
    uploads = []
    for target in state.missing():
        name = state.names[target]
        path = dist / name.removesuffix(".tar.gz") / name
        source = sources.get(target, {})
        if path.is_file():
            digest = verify_built_archive(path, target, version)
        elif artifact_id := source.get("artifact"):
            print(f"Reusing {name} from Actions artifact {artifact_id}.", flush=True)
            download_archive(repo, artifact_id, path)
            digest = verify_built_archive(path, target, version)
        elif tag := source.get("tag"):
            print(f"Reusing {name} from {tag}.", flush=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            gh_release(repo, "download", tag, "--pattern", name, "--output", str(path))
            digest = validate_archive(path, target, version)
            if source["digest"] != digest:
                raise ValueError(f"Checksum verification failed for {name} from {tag}.")
        else:
            print(f"Still missing a verified archive for {target}.")
            continue
        uploads.append(path)
        digests[name] = digest
    return digests, uploads


def release_notes(version):
    rows = []
    for platform, (targets, configuration) in SDK_PLATFORMS.items():
        names = ", ".join(f"`{target}`" for target in targets)
        rows.append(f"| {platform} | {names} | {configuration} |")
    table = "\n".join(rows)
    return (
        "Static SDK archives include V8 headers, the monolithic and runtime libraries, "
        "and the exact GN arguments and toolchain metadata in `args.gn` and `BUILD-INFO.txt`.\n\n"
        f"[Upstream V8 commit]({V8_URL}/commit/{version.revision})\n\n"
        "## Build configuration\n\n"
        "```gn\n"
        "is_debug = false\n"
        "is_component_build = false\n"
        "symbol_level = 0\n"
        "use_thin_lto = false\n"
        "v8_monolithic = true\n"
        "v8_use_external_startup_data = false\n"
        "```\n\n"
        "| Platform | SDK targets | Configuration |\n| --- | --- | --- |\n"
        f"{table}\n\n"
        "Download the required archives and run `sha256sum --ignore-missing -c SHA256SUMS`.\n"
    )


def create_draft(repo, state, version, uploads):
    # GitHub's workflow token can create the tag from the current default branch.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as notes_file:
        notes_file.write(release_notes(version))
        notes_file.flush()
        gh_release(repo, "create", state.tag, *(str(path) for path in uploads), "--draft",
                   "--title", f"V8 {version.version} SDKs", "--notes-file", notes_file.name)


def stage_release(repo, state, version, dist, digests, uploads):
    if len(digests) == len(state.names):
        manifest = dist / "SHA256SUMS"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_bytes(checksums(digests))
        digests[manifest.name] = manifest_digest(digests)
        if digests[manifest.name] != state.assets.get(manifest.name):
            uploads.append(manifest)
    if not uploads:
        return state.release
    if not state.release:
        create_draft(repo, state, version, uploads)
    else:
        existing = {asset["name"] for asset in state.release["assets"]}
        for path in uploads:
            flags = ["--clobber"] if path.name in existing else []
            gh_release(repo, "upload", state.tag, str(path), *flags)
    release = find_release(repo, state.tag)
    actual = asset_digests(release)
    if any(actual.get(name) != digest for name, digest in digests.items()):
        raise ValueError(f"GitHub did not verify all asset hashes for {state.tag}.")
    return release


def publish(repo, version, dist, sources, stage, mark_latest):
    state = release_state(repo, version)
    digests, uploads = collect_archives(repo, state, version, dist, sources)
    publish_now = len(digests) == len(state.names) and not stage
    release = state.release
    if publish_now or not published(release):
        release = stage_release(repo, state, version, dist, digests, uploads)
    if not publish_now:
        print(f"Kept verified SDKs staged for V8 {version.version}.")
        if not stage:
            raise ValueError("All targets must be available before publishing the release.")
        return
    if not published(release):
        gh_release(repo, "edit", state.tag, "--draft=false", "--prerelease=false",
                   "--latest" if mark_latest else "--latest=false")
        if not published(find_release(repo, state.tag)):
            raise ValueError(f"GitHub did not publish {state.tag}.")
    elif mark_latest:
        gh_release(repo, "edit", state.tag, "--latest")
    print(f"https://github.com/{repo}/releases/tag/{state.tag}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    planner = commands.add_parser("plan")
    planner.add_argument("--version", default="stable")
    planner.add_argument("--lock", default="")
    planner.add_argument("--reuse-runs", default="")
    publisher = commands.add_parser("publish")
    publisher.add_argument("lock")
    publisher.add_argument("dist", type=Path)
    publisher.add_argument("--sources", default="{}")
    publisher.add_argument("--stage", action="store_true")
    publisher.add_argument("--latest", action="store_true")
    args = parser.parse_args()
    repo = os.environ["GITHUB_REPOSITORY"]
    if args.command == "plan":
        version = resolve(args.version, args.lock)
        plan(repo, os.environ.get("GITHUB_REF_NAME", "main"), version, args.reuse_runs,
             not args.lock and args.version.strip() in {"", "stable"})
    else:
        publish(repo, Version.from_lock(args.lock), args.dist, json.loads(args.sources),
                args.stage, args.latest)
