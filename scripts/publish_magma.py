"""Publish Magma bundles under their own V8 version tag."""

import os
from pathlib import Path
import re
import sys
from time import sleep

from magma_provenance import file_digest
from v8_release import asset_digests, find_release, gh_release
from v8_version import VERSION


def publish(repository, version, bundles, commit):
    if not re.fullmatch(VERSION, version):
        raise ValueError("Expected a resolved V8 version")
    tag = f"v8-{version}-magma"
    prefix = f"{tag}-pc-"
    assets = {}
    for bundle in sorted(bundles.rglob("*.tar.gz")):
        if not bundle.name.startswith(prefix) or bundle.name in assets:
            raise ValueError(f"Unexpected or duplicate Magma asset: {bundle.name}")
        receipt = bundle.with_name(bundle.name.removesuffix(".tar.gz") + ".sha256")
        if receipt.read_text().splitlines() != [f"{file_digest(bundle)}  {bundle.name}"]:
            raise ValueError(f"Invalid SHA-256 receipt for {bundle.name}")
        assets.update({bundle.name: bundle, receipt.name: receipt})
    if not assets:
        raise ValueError("No verified Magma bundle to publish")

    release = find_release(repository, tag)
    digests = {name: file_digest(path) for name, path in assets.items()}
    if release is None:
        gh_release(repository, "create", tag, *(str(path) for path in assets.values()),
                   "--target", commit, "--latest=false", "--title", f"Magma V8 {version}",
                   "--notes", f"Magma SDK with V8 {version}. Each bundle includes its ABI configuration, "
                              "consumer link evidence, upstream licenses and SHA-256 lock.")
    else:
        if release["prerelease"]:
            raise ValueError(f"Unexpected prerelease at {tag}")
        uploaded = asset_digests(release)
        existing = {asset["name"] for asset in release["assets"]}
        if any(uploaded.get(name) != digests[name] for name in existing & assets.keys()):
            raise ValueError(f"A Magma release asset at {tag} has different contents")
        missing = [str(path) for name, path in assets.items() if name not in existing]
        if missing:
            gh_release(repository, "upload", tag, *missing)
        if release["draft"]:
            gh_release(repository, "edit", tag, "--draft=false", "--latest=false")

    for delay in (0, 1, 2, 4, 8):
        if delay:
            sleep(delay)
        release = find_release(repository, tag)
        if release and not release["draft"] and digests.items() <= asset_digests(release).items():
            return
    raise ValueError(f"GitHub did not verify the published Magma assets at {tag}")


if __name__ == "__main__":
    version, directory = sys.argv[1:]
    publish(os.environ["GITHUB_REPOSITORY"], version, Path(directory), os.environ["GITHUB_SHA"])
