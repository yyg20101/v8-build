"""Package and verify V8 artifacts produced by Chromium's Windows toolchain."""

import ctypes
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from build_windows import ROOT, TARGETS, read_config, run


PE_MACHINES = {"x64": 0x8664, "arm64": 0xAA64, "x86": 0x014C}
CLANG_TARGETS = {cpu: f"{arch}-pc-windows-msvc" for cpu, arch in (
    ("x64", "x86_64"), ("arm64", "aarch64"), ("x86", "i686")
)}


def response_arguments(path):
    # Windows linker response files use CreateProcess quoting rather than shell quoting.
    parse = ctypes.windll.shell32.CommandLineToArgvW
    parse.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    parse.restype = ctypes.POINTER(ctypes.c_wchar_p)
    free = ctypes.windll.kernel32.LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    argc = ctypes.c_int()
    command = "link " + " ".join(path.read_text(encoding="utf-8-sig").splitlines())
    argv = parse(command, ctypes.byref(argc))
    if not argv:
        raise ctypes.WinError()
    try:
        return [argv[i] for i in range(1, argc.value)]
    finally:
        free(argv)


def archive_runtime(v8, out, ar, package):
    archives, objects, system_args = {}, {}, {}
    for arg in response_arguments(out / "d8.exe.rsp"):
        if arg.upper().startswith(("/DEFAULTLIB:", "/NODEFAULTLIB:", "/DELAYLOAD:")):
            system_args[arg] = None
        elif not arg.startswith(("-", "/")) and Path(arg).suffix.lower() in {".lib", ".rlib", ".a"}:
            path = (out / arg).resolve()
            if path.is_file() and path.is_relative_to(v8):
                archives[path.as_posix()] = None
            elif Path(arg).name == arg or path.is_file():
                system_args[Path(arg).name] = None
            else:
                raise FileNotFoundError(f"Missing d8 link input: {path}")
        elif arg.replace("\\", "/").startswith(("obj/build/", "obj/buildtools/")) and arg.endswith(".obj"):
            objects[(out / arg).resolve().as_posix()] = None
    # Chromium's Windows libc++ is a GN source set, passed to the linker as objects.
    if not any("/obj/buildtools/third_party/libc++/" in path for path in objects):
        raise RuntimeError("The Windows link response does not contain Chromium's libc++ objects.")
    if not any(path.endswith(".rlib") for path in archives):
        raise RuntimeError("The Windows link response does not contain the V8 Rust dependencies.")

    mri = [f'CREATE "{(package / "lib/v8_runtime.lib").as_posix()}"']
    mri.extend(f'ADDLIB "{path}"' for path in archives)
    mri.extend(f'ADDMOD "{path}"' for path in objects)
    mri.extend(("SAVE", "END", ""))
    run([ar, "-M"], input="\n".join(mri), text=True, cwd=out)
    (package / "lib/windows-link.rsp").write_text(
        "".join(f'"{arg}"\n' for arg in system_args), encoding="utf-8",
    )


def require_pe(path, cpu):
    with path.open("rb") as executable:
        if executable.read(2) != b"MZ":
            raise ValueError(f"{path.name} is missing its DOS header.")
        executable.seek(0x3C)
        executable.seek(struct.unpack("<I", executable.read(4))[0])
        if executable.read(4) != b"PE\0\0":
            raise ValueError(f"{path.name} is missing its PE header.")
        if struct.unpack("<H", executable.read(2))[0] != PE_MACHINES[cpu]:
            raise ValueError(f"{path.name} does not target Windows {cpu}.")


def smoke_test(package, sample, version, cpu):
    d8 = package / "bin/d8.exe"
    require_pe(d8, cpu)
    require_pe(sample, cpu)
    script = f'''
        if (version() !== "{version}" || 6 * 7 !== 42 ||
            new Intl.NumberFormat("en-US").format(1234.5) !== "1,234.5" ||
            String(Temporal.PlainDate.from("2026-01-02")) !== "2026-01-02") {{
          throw new Error("V8 build version or runtime smoke test failed");
        }}
        const module = new WebAssembly.Module(new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0]));
        new WebAssembly.Instance(module);
        print("Windows {cpu} V8 {version}: JavaScript, ICU, WebAssembly and Temporal passed");
    '''
    run([d8, "-e", script], cwd=package)
    result = subprocess.check_output([sample], cwd=package, text=True)
    print(result, end="")
    if not {"Hello, World!", "3 + 4 = 7"}.issubset(result.splitlines()):
        raise RuntimeError("The C++ embedding smoke test failed.")


def copy_licenses(v8, package):
    shutil.copy2(v8 / "LICENSE", package)
    for tree in ("third_party", "buildtools"):
        for directory, subdirs, files in os.walk(v8 / tree):
            subdirs[:] = [name for name in subdirs if name not in {".git", ".cipd"}]
            for name in files:
                if name.startswith(("LICENSE", "COPYING", "NOTICE", "COPYRIGHT")):
                    source = Path(directory, name)
                    if source.is_file():
                        output = package / "licenses" / source.relative_to(v8)
                        output.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, output)


def checksum(archive):
    with archive.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return f"{digest}  {archive.name}\n".encode()


def create_package(work, dist, scratch, target, version, revision, depot_revision):
    cpu = TARGETS[target]
    triple = CLANG_TARGETS[cpu]
    name = f"v8-{version}-{target}"
    v8 = work / "v8"
    if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=v8, text=True).strip() != revision:
        raise RuntimeError("The compiled V8 commit does not match the version lock.")
    out = v8 / "out" / target
    gn = v8 / "buildtools/win/gn.exe"
    llvm = v8 / "third_party/llvm-build/Release+Asserts/bin"
    clang = llvm / "clang-cl.exe"
    toolchain = os.environ.copy()
    toolchain.update(
        entry.split("=", 1)
        for entry in (out / f"environment.{cpu}").read_text(encoding="utf-8").split("\0")
        if "=" in entry
    )
    sdk = re.search(r"Windows Kits[\\/]10[\\/]Lib[\\/]([\d.]+)", toolchain["LIB"], re.IGNORECASE)
    if not sdk:
        raise RuntimeError("Could not identify the Windows SDK in the GN toolchain environment.")
    clang_version = subprocess.check_output([clang, "--version"], cwd=out, text=True).splitlines()[0]
    print(clang_version, flush=True)

    package = scratch / name
    for directory in ("bin", "lib", "examples"):
        (package / directory).mkdir(parents=True, exist_ok=True)
    shutil.copy2(out / "d8.exe", package / "bin")
    monolith = out / "obj/v8_monolith.lib"
    with monolith.open("rb") as library:
        if library.read(8) == b"!<thin>\n":
            raise ValueError("The V8 monolith is a thin archive.")
    shutil.copy2(monolith, package / "lib")
    shutil.copytree(v8 / "include", package / "include")
    shutil.copy2(v8 / "out" / f"sdk-{target}" / "gen/include/v8-gn.h", package / "include")
    shutil.copy2(v8 / "samples/hello-world.cc", package / "examples")
    shutil.copy2(out / "args.gn", package)
    shutil.copytree(v8 / "third_party/libc++/src/include", package / "libcxx/include")
    for header in ("__assertion_handler", "__config_site"):
        shutil.copy2(v8 / "buildtools/third_party/libc++" / header, package / "libcxx/include")
    gn_env = {
        **os.environ,
        "DEPOT_TOOLS_WIN_TOOLCHAIN": "0",
        "DEPOT_TOOLS_UPDATE": "0",
        "PATH": str(work / "depot_tools") + os.pathsep + os.environ["PATH"],
    }
    defines = subprocess.check_output(
        [gn, "desc", out, "//:d8", "defines"], cwd=v8, env=gn_env, text=True,
    ).splitlines()
    prefixes = ("_LIBCPP_", "_HAS_EXCEPTIONS", "_WIN32_WINNT", "WINVER", "NOMINMAX")
    defines = [define.strip() for define in defines if define.strip().startswith(prefixes)]
    if not any(define.startswith("_LIBCPP_HARDENING_MODE=") for define in defines):
        raise RuntimeError("The d8 build is missing the libc++ hardening mode.")
    (package / "libcxx/defines.rsp").write_text(
        "".join(f'/D"{define}"\n' for define in defines), encoding="utf-8",
    )
    # Chromium's Windows Clang bundle contains the compiler and linker. Use
    # the runner's LLVM archiver to combine the non-LTO COFF libraries.
    ar = shutil.which("llvm-ar.exe")
    if not ar:
        raise RuntimeError("llvm-ar.exe from the runner's LLVM installation is required.")
    archive_runtime(v8, out, ar, package)
    copy_licenses(v8, package)
    (package / "BUILD-INFO.txt").write_text(
        f"V8_VERSION={version}\nV8_COMMIT={revision}\nDEPOT_TOOLS_COMMIT={depot_revision}\n"
        f"BUILD_TARGET={target}\nWINDOWS_ARCH={cpu}\nWINDOWS_CLANG_TARGET={triple}\n"
        f"WINDOWS_SDK={sdk[1]}\nCLANG_VERSION={clang_version}\n",
        encoding="utf-8", newline="\n",
    )
    archive = dist / f"{name}.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=6) as tar:
        tar.add(package, arcname=name)
    extracted = scratch / "extracted"
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(extracted, filter="data")
    package = extracted / name
    sample = (dist if cpu == "arm64" else scratch) / "hello-world.exe"
    run(
        [
            clang, f"--target={triple}", "-fuse-ld=lld", "/nologo", "/std:c++20", "/MT",
            "/GR-", "/clang:-fno-exceptions", "/DV8_GN_HEADER", "/I.", "/Iinclude",
            "-Ilibcxx/include", "@libcxx/defines.rsp", "examples/hello-world.cc",
            "lib/v8_monolith.lib", "lib/v8_runtime.lib", f"/Fe{sample}", "/link",
            "@lib/windows-link.rsp",
        ],
        cwd=package, env=toolchain,
    )
    require_pe(package / "bin/d8.exe", cpu)
    require_pe(sample, cpu)
    print(f"Windows {cpu} SDK cross-link and PE checks passed.", flush=True)
    if cpu != "arm64":
        smoke_test(package, sample, version, cpu)
    (dist / "SHA256SUMS").write_bytes(checksum(archive))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"version={version}\nrevision={revision}\npackage={name}", file=output)


def verify_candidate(dist, scratch, target, version, revision, depot_revision):
    name = f"v8-{version}-{target}"
    archive = dist / f"{name}.tar.gz"
    if (dist / "SHA256SUMS").read_bytes() != checksum(archive):
        raise ValueError(f"Invalid checksum for {archive.name}.")
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(scratch, filter="data")
    package = scratch / name
    info = set((package / "BUILD-INFO.txt").read_text(encoding="utf-8").splitlines())
    expected = {
        f"V8_VERSION={version}", f"V8_COMMIT={revision}",
        f"DEPOT_TOOLS_COMMIT={depot_revision}", f"BUILD_TARGET={target}",
    }
    if not expected.issubset(info):
        raise ValueError("The archive does not match the version lock.")
    smoke_test(package, dist / "hello-world.exe", version, TARGETS[target])


if __name__ == "__main__":
    action, *args = sys.argv[1:]
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="v8-sdk-") as temp:
        if action == "package":
            create_package(Path(args[0]).resolve(), dist, Path(temp), *read_config())
        elif action == "verify":
            verify_candidate(dist, Path(temp), *read_config())
        else:
            raise SystemExit(f"Unknown Windows SDK action: {action}")
