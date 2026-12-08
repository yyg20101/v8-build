"""Build pinned V8 d8 and v8_monolith with Chromium's Windows toolchain."""

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TARGETS = {"windows-x64": "x64", "windows-arm64": "arm64", "windows-x86": "x86"}
V8_URL = "https://chromium.googlesource.com/v8/v8.git"
DEPOT_TOOLS_URL = "https://chromium.googlesource.com/chromium/tools/depot_tools.git"


def read_config():
    target = os.environ["V8_TARGET"]
    if target not in TARGETS:
        raise ValueError(f"Unsupported Windows build target: {target}")
    lock = Path(os.environ["V8_LOCK_FILE"]).read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"\d+(?:\.\d+){2,3} [0-9a-f]{40} [0-9a-f]{40}", lock):
        raise ValueError("Expected a V8 version and two full Git revisions in V8_LOCK_FILE.")
    version, revision, depot_revision = lock.split()
    return target, version, revision, depot_revision


def run(args, retries=1, **kwargs):
    for attempt in range(retries):
        try:
            return subprocess.run(args, check=True, **kwargs)
        except subprocess.CalledProcessError:
            if attempt + 1 == retries:
                raise
            time.sleep(5 * (attempt + 1))


def checkout(git, path, url, revision):
    run([git, "init", "--quiet", path])
    run([git, "-C", path, "remote", "add", "origin", url])
    run([git, "-C", path, "fetch", "--no-tags", "--depth=1", "origin", revision], retries=3)
    run([git, "-C", path, "checkout", "--quiet", "--detach", revision])


def build(work):
    target, _, revision, depot_revision = read_config()
    cpu = TARGETS[target]
    work.mkdir(parents=True, exist_ok=True)

    os.environ.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_COUNT="3",
        GIT_CONFIG_KEY_0="core.longpaths",
        GIT_CONFIG_VALUE_0="true",
        GIT_CONFIG_KEY_1="core.autocrlf",
        GIT_CONFIG_VALUE_1="false",
        GIT_CONFIG_KEY_2="core.symlinks",
        GIT_CONFIG_VALUE_2="true",
        DEPOT_TOOLS_UPDATE="0",
        DEPOT_TOOLS_WIN_TOOLCHAIN="0",
    )
    git = shutil.which("git")
    if not git:
        raise RuntimeError("Git for Windows is required.")
    depot_tools = work / "depot_tools"
    checkout(git, depot_tools, DEPOT_TOOLS_URL, depot_revision)
    os.environ["PATH"] = str(depot_tools) + os.pathsep + os.environ["PATH"]
    cmd = ["cmd.exe", "/d", "/c", "call"]
    run([*cmd, depot_tools / "bootstrap/win_tools.bat"], cwd=work, retries=3)

    gclient = depot_tools / "gclient.bat"
    run([*cmd, gclient, "config", "--unmanaged", "--name", "v8", V8_URL], cwd=work)
    v8 = work / "v8"
    checkout(git, v8, V8_URL, revision)
    run([*cmd, gclient, "sync", "--no-history", "--jobs", "4"], cwd=work, retries=3)
    actual = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=v8, text=True).strip()
    if actual != revision:
        raise RuntimeError("gclient checked out an unexpected V8 revision.")

    args = (ROOT / "args/windows.gn").read_text(encoding="utf-8")
    args += f'\ntarget_cpu = "{cpu}"\n'
    if cpu in {"x64", "arm64"}:
        args += "v8_enable_sandbox = true\n"
    if os.environ.get("V8_USE_SCCACHE") == "1":
        args += 'cc_wrapper = "sccache"\n'
    out = Path("out") / target
    headers = Path("out") / f"sdk-{target}"
    gn = v8 / "buildtools/win/gn.exe"
    ninja = v8 / "third_party/ninja/ninja.exe"
    for directory, config in (
        (out, args),
        (headers, args + "\nv8_generate_external_defines_header = true\n"),
    ):
        (v8 / directory).mkdir(parents=True, exist_ok=True)
        (v8 / directory / "args.gn").write_text(config, encoding="utf-8", newline="\n")
        run([gn, "gen", directory, "--fail-on-unused-args"], cwd=v8)
    run([ninja, "-C", headers, "gen_v8_gn"], cwd=v8)
    run([ninja, "-C", out, "-j", "4", "-d", "keeprsp", "d8", "v8_monolith"], cwd=v8)


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
