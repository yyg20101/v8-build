"""Select a locally validated Android ARM64 builtins profile."""

import hashlib
import json
from pathlib import Path
import re

from magma_provenance import file_digest, source_patch_receipt


PGO_MODES = ("auto", "off")
PROFILE_ROOT = Path(__file__).resolve().parents[1] / "profiles/magma"


def profile_path(root, version, pc):
    return root / ".".join(version.version.split(".")[:2]) / f"arm64-pc-{pc}.profile"


def profile_identity(version, pc):
    return {
        "schema": 1, "target": "android-arm64", "pointerCompression": pc,
        "v8Version": version.version, "v8Revision": version.revision,
        "depotToolsRevision": version.depot_tools,
    }


def configuration_digest(arguments, arm64_opt_mode="speed"):
    serialized = json.dumps(
        {"args": arguments, "patches": source_patch_receipt("android-arm64", arm64_opt_mode)},
        sort_keys=True,
    )
    return hashlib.sha256(serialized.encode()).hexdigest()


def discover_profile(root, version, pc, arm64_opt_mode, arguments, requested):
    if requested not in PGO_MODES:
        raise ValueError("Builtins PGO must be auto or off")

    def result(status, **details):
        return None, {"requested": requested, "status": status, "enabled": False, **details}

    if requested == "off":
        return result("disabled")
    if version is None:
        return result("no-version-lock")

    path = profile_path(root, version, pc)
    label = (Path("profiles/magma") / path.relative_to(root)).as_posix()
    lock = path.with_suffix(".lock.json")
    try:
        metadata = json.loads(lock.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return result("missing-lock" if path.is_file() else "missing", profile=label)
    except (OSError, ValueError):
        return result("invalid-lock", profile=label)
    if not isinstance(metadata, dict) or metadata.get("schema") != 1:
        return result("invalid-lock", profile=label)
    if any(metadata.get(key) != value for key, value in profile_identity(version, pc).items()):
        return result("version-or-target-mismatch", profile=label)
    checks = metadata.get("configurations")
    verification = checks.get(arm64_opt_mode) if isinstance(checks, dict) else None
    expected = configuration_digest(arguments, arm64_opt_mode)
    if not isinstance(verification, dict) or verification.get("configSha256") != expected:
        return result("configuration-mismatch", profile=label)
    moved = verification.get("reorderedBuiltins")
    if verification.get("androidSnapshot") != "passed" or type(moved) is not int or moved <= 0:
        return result("unverified", profile=label)
    digest = metadata.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return result("invalid-lock", profile=label)
    try:
        if path.stat().st_size == 0 or file_digest(path) != digest:
            return result("checksum-mismatch", profile=label)
    except FileNotFoundError:
        return result("missing", profile=label)
    except OSError:
        return result("unreadable", profile=label)
    return path.resolve(), {
        "requested": requested, "status": "enabled", "enabled": True,
        "profile": label, "sha256": digest, "configSha256": expected,
        "reorderedBuiltins": moved,
    }


def with_profile(arguments, path):
    disabled = "v8_enable_builtins_optimization = false\n"
    if not arguments.endswith(disabled):
        raise ValueError("Expected a Magma baseline with builtins PGO disabled")
    quoted_path = json.dumps(path.resolve().as_posix(), ensure_ascii=False).replace("$", r"\$")
    return arguments.removesuffix(disabled) + (
        "# Use the validated Magma no-sandbox ARM64 profile.\n"
        "v8_enable_builtins_optimization = true\n"
        f"v8_builtins_profiling_log_file = {quoted_path}\n"
    )
