"""Trace shipped V8 objects and collect their upstream license files."""

from base64 import b64decode
from collections import defaultdict
from functools import cache
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

from v8_version import fetch


LICENSE_PREFIXES = ("LICENSE", "LICENCE", "COPYING", "NOTICE", "COPYRIGHT")
TRANSLATION_UNITS = {".c", ".cc", ".cpp", ".m", ".mm", ".s", ".S", ".asm"}
ROOT = Path(__file__).resolve().parents[1]
ANDROID_ARM64_SIZE_PATCH = Path("patches/magma/android-arm64-size.patch")
TURBOLEV_PATCH = Path("patches/magma/turbolev-no-cped.patch")
PATCHES = (
    ANDROID_ARM64_SIZE_PATCH,
    TURBOLEV_PATCH,
)


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def output(*command, cwd=None):
    return subprocess.check_output(command, cwd=cwd, text=True).strip()


def selected_patches(target=None, arm64_opt_mode="speed"):
    patches = []
    if arm64_opt_mode == "size" and (target is None or target == "android-arm64"):
        patches.append(ANDROID_ARM64_SIZE_PATCH)
    patches.append(TURBOLEV_PATCH)
    return tuple(patches)


def turbolev_cped_fixed_upstream(source):
    result = subprocess.run(
        ["git", "show", "HEAD:src/compiler/turboshaft/turbolev-graph-builder.cc"],
        cwd=source, text=True, capture_output=True,
    )
    if result.returncode != 0:
        return False
    match = re.search(
        r"#ifdef\s+V8_ENABLE_CONTINUATION_PRESERVED_EMBEDDER_DATA\b(.*?)#endif\b",
        result.stdout,
        re.DOTALL,
    )
    if not match:
        return False
    _, sep, fallback = match.group(1).partition("#else")
    return bool(sep) and (
        "GetContinuationPreservedEmbedderData" in fallback
        and "SetContinuationPreservedEmbedderData" in fallback
    )


def active_patches(source, target=None, arm64_opt_mode="speed"):
    fixed_turbolev = turbolev_cped_fixed_upstream(source)
    return [
        ROOT / path for path in selected_patches(target, arm64_opt_mode)
        if not (path == TURBOLEV_PATCH and fixed_turbolev)
    ]


def source_patch_receipt(target=None, arm64_opt_mode="speed", *, source=None):
    fixed_turbolev = source is not None and turbolev_cped_fixed_upstream(source)
    receipt = []
    for path in selected_patches(target, arm64_opt_mode):
        entry = {"path": path.as_posix(), "sha256": file_digest(ROOT / path)}
        if path == TURBOLEV_PATCH and fixed_turbolev:
            entry["status"] = "fixed-upstream"
        receipt.append(entry)
    return receipt


def apply_source_patch(source, target=None, arm64_opt_mode="speed"):
    patches = active_patches(source, target, arm64_opt_mode)
    if patches:
        subprocess.run(["git", "apply", "--index", *patches], cwd=source, check=True)
    verify_source_patch(source, target, arm64_opt_mode)


def verify_source_patch(source, target=None, arm64_opt_mode="speed"):
    # Check both the index and worktree, including on a cached packaging retry.
    patches = active_patches(source, target, arm64_opt_mode)
    if patches:
        subprocess.run(["git", "apply", "--reverse", "--check", "--index", *patches],
                       cwd=source, check=True)
        expected = output("git", "apply", "--numstat", *patches, cwd=source).splitlines()
    else:
        expected = []
        if output("git", "diff", "--cached", "--numstat", cwd=source):
            raise ValueError("The V8 checkout contains staged changes beyond the recorded Magma patches")
    if output("git", "diff", "HEAD", "--numstat", cwd=source).splitlines() != expected:
        raise ValueError("The V8 checkout contains changes beyond the recorded Magma patches")


def archive_members(archive):
    """Read regular GNU and BSD ar member names and contents."""
    names = b""
    with archive.open("rb") as stream:
        if stream.read(8) != b"!<arch>\n":
            raise ValueError(f"Expected a portable static archive: {archive}")
        while header := stream.read(60):
            if len(header) != 60 or header[-2:] != b"`\n":
                raise ValueError(f"Malformed ar header in {archive}")
            name = header[:16].decode().rstrip()
            size = int(header[48:58])
            member = stream.read(size)
            if len(member) != size:
                raise ValueError(f"Truncated archive member {name}")
            stream.read(size % 2)
            if name == "//":
                names = member
                continue
            if name in ("/", "/SYM64/"):
                continue
            if name.startswith("#1/"):
                length = int(name[3:])
                name = member[:length].rstrip(b"\0").decode()
                member = member[length:]
            elif name.startswith("/") and name[1:].isdigit():
                offset = int(name[1:])
                name = names[offset:].split(b"\n", 1)[0].rstrip(b"/\0").decode()
            else:
                name = name.removesuffix("/")
            if not name.startswith("__.SYMDEF"):
                yield name, hashlib.sha256(member).hexdigest()


def ninja_graph(raw, build):
    nodes, rules, incoming, aliases = {}, {}, defaultdict(list), set()
    for line in raw.splitlines():
        if node := re.fullmatch(r'"([^"]+)" \[label=(".*?")(, shape=ellipse)?\]', line):
            name, label, rule = node.groups()
            nodes[name] = json.loads(label)
            if rule:
                rules[name] = nodes[name]
        if edge := re.match(r'"([^"]+)" -> "([^"]+)"', line):
            if "style=dotted" not in line:
                source, destination = edge.groups()
                incoming[destination].append(source)
                if '[label=" phony"]' in line:
                    aliases.add(destination)
    deps = {}
    for node, parents in incoming.items():
        if node in nodes and node not in rules:
            if any(rules.get(parent) == "phony" for parent in parents):
                aliases.add(node)
            deps[node] = tuple(file for parent in parents for file in
                               (incoming.get(parent, ()) if parent in rules else (parent,)))

    @cache
    def inputs(node):
        if node in aliases:
            return tuple(path for parent in deps[node] for path in inputs(parent))
        return ((build / nodes[node]).resolve(),) if node in nodes else ()

    return {(build / nodes[node]).resolve(): {path for parent in parents for path in inputs(parent)}
            for node, parents in deps.items() if node not in aliases}


def compiler_deps(raw, resolve):
    deps = {}
    current = None
    for line in raw.splitlines():
        if match := re.match(r"^(.+): #deps \d+,", line):
            current = deps.setdefault(resolve(match[1]), set())
        elif current is not None and line.startswith("    "):
            current.add(resolve(line.strip()))
    return deps


def source_inputs(source, build, observed, graph):
    pending = list(observed)
    seen = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        if path.is_relative_to(build):
            # An action may consume a host executable. Its sources belong to the build tools.
            pending.extend(parent for parent in graph.get(path, ())
                           if parent.suffix not in ("", ".o", ".a", ".so", ".dylib", ".stamp", ".rsp"))
        elif path.is_relative_to(source) and path.is_file() and path.suffix not in (".py", ".sh", ".pl"):
            yield path.relative_to(source)


def license_files(source, component, paths):
    scopes = {component}
    for path in paths:
        scopes.update(parent for parent in path.parents if parent.is_relative_to(component))
    licenses = {
        path.relative_to(source) for scope in scopes for directory in (source / scope, source / scope / "LICENSES")
        if directory.is_dir() for path in directory.iterdir()
        if path.is_file() and path.name.upper().startswith(LICENSE_PREFIXES)
    }
    return sorted(licenses)


def partition_alloc_license(source, component, paths):
    """Resolve Chromium's original license for the split PartitionAlloc checkout."""
    checkout = source / component
    repository = "https://chromium.googlesource.com/chromium/src"
    if output("git", "remote", "get-url", "origin", cwd=checkout) != (
        f"{repository}/base/allocator/partition_allocator.git"
    ):
        raise ValueError("PartitionAlloc did not come from the official Chromium split")
    message = output("git", "log", "-1", "--format=%B", cwd=checkout)
    match = re.search(r"^GitOrigin-RevId: ([0-9a-f]{40})$", message, re.MULTILINE)
    if not match:
        raise ValueError("PartitionAlloc is missing its Chromium source revision")
    revision = match[1]
    relative_path = next((path for path in sorted(paths) if path.suffix == ".cc"), min(paths))
    upstream_path = "base/allocator/partition_allocator/" + relative_path.relative_to(component).as_posix()
    upstream = b64decode(fetch(f"{repository}/+/{revision}/{upstream_path}?format=TEXT"))
    code_digest = hashlib.sha256(upstream).hexdigest()
    if code_digest != file_digest(source / relative_path):
        raise ValueError("Linked PartitionAlloc source does not match its Chromium origin")
    original = b64decode(fetch(f"{repository}/+/{revision}/LICENSE?format=TEXT"))
    if not original:
        raise ValueError("Missing the original Chromium LICENSE for PartitionAlloc")
    return original, {
        "repository": f"{repository}.git", "revision": revision, "licensePath": "LICENSE",
        "splitRevision": output("git", "rev-parse", "HEAD", cwd=checkout),
        "matchedSource": upstream_path, "matchedSourceSha256": code_digest,
    }


def clang_resource_license(source, component):
    version = output(source / component / "Release+Asserts/bin/clang", "--version")
    match = re.search(r"llvm-project ([0-9a-f]{40})\)", version)
    if not match:
        raise ValueError("Compiler resource headers are missing their official LLVM source revision")
    repository = "https://github.com/llvm/llvm-project"
    revision = match[1]
    path = "clang/LICENSE.TXT"
    original = fetch(f"https://raw.githubusercontent.com/llvm/llvm-project/{revision}/{path}")
    return original, {"repository": repository, "revision": revision, "licensePath": path}


def copy_licenses(source, package, components, compiled_sources=None):
    notices = package / "licenses"
    notices.mkdir()
    roots = {}
    for path in sorted(source.iterdir()):
        if path.is_file() and path.name.upper().startswith(LICENSE_PREFIXES):
            shutil.copyfile(path, notices / path.name)
            roots[f"licenses/{path.name}"] = file_digest(path)
    if "licenses/LICENSE" not in roots:
        raise ValueError("Missing V8 upstream LICENSE")
    distributed = {}
    for component, paths in sorted(components.items()):
        proof = {}
        record = {
            "inputs": sorted(path.as_posix() for path in paths),
            "compiledSources": sorted(path.as_posix() for path in (compiled_sources or {}).get(component, ())),
            "licenseFiles": proof,
        }
        for original in license_files(source, component, paths):
            destination = notices / original
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / original, destination)
            proof[destination.relative_to(package).as_posix()] = file_digest(destination)
        if component == Path("third_party/partition_alloc"):
            original, origin = partition_alloc_license(source, component, paths)
            destination = notices / component / "chromium/LICENSE"
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(original)
            proof[destination.relative_to(package).as_posix()] = file_digest(destination)
            record["licenseOrigin"] = origin
        if component == Path("third_party/llvm-build") and not proof:
            original, origin = clang_resource_license(source, component)
            destination = notices / component / "LICENSE.TXT"
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(original)
            proof[destination.relative_to(package).as_posix()] = file_digest(destination)
            record["licenseOrigin"] = origin
        if not proof:
            raise ValueError(f"Linked third-party component {component} has no LICENSE/NOTICE. Review {source / component}.")
        distributed[component.as_posix()] = record
    write_json(package / "linked-third-party-licenses.json", {"v8": roots, "components": distributed})


def trace_archive(source, build, package, archive, ar):
    target = "obj/libv8_monolith.a"
    ninja = (source / "third_party/ninja/ninja", "-C", build)
    raw_inputs = output(*ninja, "-t", "inputs", target)
    graph = ninja_graph(output(*ninja, "-t", "graph", target), build)
    names = output(ar, "t", build / target).splitlines()

    @cache
    def resolve(path):
        return (build / path).resolve()

    reachable = {resolve(path) for path in raw_inputs.splitlines()}
    candidates = defaultdict(list)
    for edge in json.loads(output(*ninja, "-t", "compdb", "-x")):
        obj = resolve(edge["output"])
        if obj.suffix == ".o" and obj in reachable and obj.is_file():
            candidates[obj.name].append((obj, resolve(edge["file"])))
    dependencies = compiler_deps(output(*ninja, "-t", "deps"), resolve)
    compiled = set()
    components = defaultdict(set)
    compiled_sources = defaultdict(set)
    report = []
    archives = list(archive_members(archive))
    if not archives or sorted(Path(name).name for name in names) != sorted(Path(name).name for name, _ in archives):
        raise ValueError("llvm-ar member inventory does not match the packaged V8 archive")
    digest = cache(file_digest)
    for name, fingerprint in archives:
        matches = [(obj, src) for obj, src in candidates[Path(name).name]
                   if obj not in compiled and digest(obj) == fingerprint]
        if len(matches) > 1:
            direct = [pair for pair in matches if pair[0] in graph.get(build / target, ())]
            if direct:
                matches = direct
        if len(matches) != 1:
            exact = [pair for pair in matches if pair[0] == resolve(name)]
            if len(exact) != 1:
                raise ValueError(f"Expected one Ninja object for archive member {name}, found {len(matches)}")
            matches = exact
        obj, src = matches[0]
        compiled.add(obj)
        compiler_inputs = {src, *dependencies.get(obj, ())}
        units = {path.relative_to(source) for path in compiler_inputs
                 if path.suffix in TRANSLATION_UNITS and path.is_relative_to(source)
                 and not path.is_relative_to(build)}
        inputs = set(source_inputs(source, build, compiler_inputs, graph))
        for path in inputs:
            if "third_party" in path.parts[:-1]:
                component = Path(*path.parts[:path.parts.index("third_party") + 2])
                components[component].add(path)
                if path in units:
                    compiled_sources[component].add(path)
        report.append(f"{name}\t{obj.relative_to(build)}\t{src.relative_to(source)}\t{fingerprint}")
    (package / "linked-inputs.txt").write_text(
        f"Archive members: {len(archives)}\n"
        f"Linked third-party components: {len(components)}\n\n"
        "Archive member\tNinja object\tCompiler source\tObject SHA-256\n"
        + "\n".join(report) + "\n\nNinja dependency graph inputs (including build tools)\n"
        + raw_inputs + "\n",
        encoding="utf-8",
    )
    copy_licenses(source, package, components, compiled_sources)
    return len(archives), len(components)
