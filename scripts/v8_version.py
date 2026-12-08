"""Resolve a V8 selector to one upstream tag and its pinned tools."""

import json
import os
import re
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


SHA1 = r"[0-9a-f]{40}"
VERSION = r"[0-9]+(?:\.[0-9]+){2,3}"
V8_URL = "https://github.com/v8/v8"
RAW_V8 = "https://raw.githubusercontent.com/v8/v8"
V8_GITILES = "https://chromium.googlesource.com/v8/v8"
STABLE_URL = (
    "https://chromiumdash.appspot.com/fetch_releases?channel=Stable&platform=Android&num=1"
)


@dataclass(frozen=True)
class Version:
    version: str
    revision: str
    depot_tools: str

    @classmethod
    def from_lock(cls, lock):
        if not re.fullmatch(rf"{VERSION} {SHA1} {SHA1}", lock):
            raise ValueError("Expected a V8 version and two full Git revisions.")
        return cls(*lock.split())

    def lock(self):
        return f"{self.version} {self.revision} {self.depot_tools}"


def fetch(url, headers=None):
    request = Request(url, headers=headers or {})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=30) as response:
                return response.read()
        except HTTPError as error:
            if error.code not in {429, 500, 502, 503, 504} or attempt == 2:
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(5 * (attempt + 1))


def github(endpoint):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token := os.environ.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    return json.loads(fetch(f"https://api.github.com/{endpoint}", headers))


def tag_revision(tag_name):
    tag = github(f"repos/v8/v8/git/ref/tags/{tag_name}")["object"]
    while tag["type"] == "tag":
        tag = github(f"repos/v8/v8/git/tags/{tag['sha']}")["object"]
    if tag["type"] != "commit" or not re.fullmatch(SHA1, tag["sha"]):
        raise ValueError(f"V8 tag {tag_name} does not point to a commit.")
    return tag["sha"]


def resolve(selector="stable", lock=""):
    selector = selector.strip() or "stable"
    requested = Version.from_lock(lock) if lock else None
    exact_tag = None
    if requested:
        if selector != "stable":
            raise ValueError("Provide one version selector or a version_lock.")
        revision = requested.revision
        source = "Pinned V8 revision"
    elif selector == "stable":
        stable = json.loads(fetch(STABLE_URL))[0]
        if (stable["channel"], stable["platform"]) != ("Stable", "Android"):
            raise ValueError("Chrome Dash did not return an Android Stable release.")
        revision = stable["hashes"]["v8"]
        source = f"Chrome Android Stable {stable['version']}"
    elif re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", selector):
        parts = selector.split(".")
        if len(parts) == 4:
            exact_tag = selector.removesuffix(".0")
            revision = tag_revision(exact_tag)
            source = f"V8 tag {exact_tag}"
        else:
            series = ".".join(parts[:2])
            ref = f"refs/branch-heads/{series}"
            response = fetch(f"{V8_GITILES}/+/{ref}?format=JSON")
            revision = json.loads(response.removeprefix(b")]}'\n"))["commit"]
            source = f"V8 maintenance branch {series}"
    else:
        raise ValueError("Use stable, a V8 series such as 15.9 or 15.9.128, or an exact tag.")

    if not re.fullmatch(SHA1, revision):
        raise ValueError(f"{source} did not return a valid V8 commit.")
    header = fetch(f"{RAW_V8}/{revision}/include/v8-version.h").decode()
    macros = dict(re.findall(r"^#define V8_(\w+) +([0-9]+)$", header, re.MULTILINE))
    if macros["IS_CANDIDATE_VERSION"] != "0":
        raise ValueError(f"V8 {revision} is marked as a candidate version.")
    parts = [macros[key] for key in ("MAJOR_VERSION", "MINOR_VERSION", "BUILD_NUMBER")]
    if macros["PATCH_LEVEL"] != "0":
        parts.append(macros["PATCH_LEVEL"])
    version = ".".join(parts)
    if exact_tag:
        if version != exact_tag:
            raise ValueError(f"V8 tag {exact_tag} contains version {version}.")
    elif not requested and selector != "stable":
        if version != selector and not version.startswith(f"{selector}."):
            raise ValueError(f"{source} currently resolves to {version}, outside {selector}.")
    if not exact_tag and tag_revision(version) != revision:
        raise ValueError(f"V8 tag {version} does not match {source} ({revision}).")

    deps = fetch(f"{RAW_V8}/{revision}/DEPS").decode()
    depot_tools = re.search(
        rf"""['"]third_party/depot_tools['"]:\s*Var\('chromium_url'\)\s*\+\s*"""
        rf"""'/chromium/tools/depot_tools\.git'\s*\+\s*'@'\s*\+\s*'({SHA1})'""",
        deps,
    )
    if not depot_tools:
        raise ValueError(f"V8 {version} DEPS does not declare a supported depot_tools pin.")
    result = Version(version, revision, depot_tools[1])
    if requested and result != requested:
        raise ValueError("The version_lock disagrees with the upstream V8 tag or DEPS.")
    print(f"{source} resolves to V8 {version} ({revision}).")
    return result
