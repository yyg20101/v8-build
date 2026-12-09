"""Open one tracking issue when Chrome Android Stable moves past the Magma V8 lock."""

import argparse
import json
import os
import subprocess
from urllib.error import HTTPError

from magma_config import load_magma_lock
from v8_version import STABLE_URL, V8_URL, github, resolve


LABEL = "security-check"
MARKER = "<!-- magma-v8-stable-update -->"
TITLE = "检查 Magma V8 稳定版更新"


def version_key(version):
    parts = tuple(map(int, version.split(".")))
    return parts + (0,) * (4 - len(parts))


def update_kind(locked, stable):
    current, available = version_key(locked.version), version_key(stable.version)
    if available <= current:
        return None
    return "同分支稳定补丁" if available[:3] == current[:3] else "新版稳定 V8"


def issue_body(locked, stable, kind):
    return (
        f"{MARKER}\n\n"
        f"Chromium Dash 的 Chrome Android Stable 已采用 {kind}。\n\n"
        "| Magma 锁定版本 | Android Stable 使用的 V8 |\n"
        "| --- | --- |\n"
        f"| [{locked.version}]({V8_URL}/commit/{locked.revision}) | "
        f"[{stable.version}]({V8_URL}/commit/{stable.revision}) |\n\n"
        "请对照 Chrome Android 发布公告核验适用的 CVE，并验收 Magma SDK 后再更新锁文件。\n\n"
        f"[Chromium Dash Android Stable]({STABLE_URL}) · "
        "[Chrome Releases Android 公告](https://chromereleases.googleblog.com/search/label/Android)\n"
    )


def write_issue_api(method, endpoint, data):
    subprocess.run(["gh", "api", "--method", method, endpoint, "--input", "-"],
                   input=json.dumps(data), text=True, check=True, stdout=subprocess.DEVNULL)


def upsert_issue(repository, body):
    path = f"repos/{repository}"
    try:
        github(f"{path}/labels/{LABEL}")
    except HTTPError as error:
        if error.code != 404:
            raise
        write_issue_api("POST", f"{path}/labels", {
            "name": LABEL, "color": "D93F0B", "description": "Magma V8 security and stable update review",
        })

    page = 1
    while True:
        issues = github(f"{path}/issues?state=open&labels={LABEL}&per_page=100&page={page}")
        for issue in issues:
            if "pull_request" in issue or MARKER not in (issue["body"] or ""):
                continue
            if issue["title"] != TITLE or issue["body"].strip() != body.strip():
                write_issue_api("PATCH", f"{path}/issues/{issue['number']}", {"title": TITLE, "body": body})
            print(f"V8 update tracking issue #{issue['number']}")
            return
        if len(issues) < 100:
            break
        page += 1
    write_issue_api("POST", f"{path}/issues", {"title": TITLE, "body": body, "labels": [LABEL]})
    print("Created the Magma V8 update tracking issue.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    options = parser.parse_args()
    locked = load_magma_lock()
    stable = resolve("stable")
    if kind := update_kind(locked, stable):
        body = issue_body(locked, stable, kind)
        if options.dry_run:
            print(body)
        else:
            upsert_issue(os.environ["GITHUB_REPOSITORY"], body)
    else:
        print(f"Magma V8 {locked.version} is at or above Android Stable V8 {stable.version}.")


if __name__ == "__main__":
    main()
