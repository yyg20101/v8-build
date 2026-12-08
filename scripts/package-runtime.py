"""Archive the C++ and Rust runtime inputs used by the V8 d8 link."""

import argparse
import shlex
import subprocess
from pathlib import Path


def apple_archives(out, archives, target, scratch):
    arch = "x86_64" if target.endswith("-x64") else "arm64"
    fat_magic = {b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf", b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca"}
    result = []
    for index, archive in enumerate(archives):
        path = out / archive
        with path.open("rb") as library:
            universal = library.read(4) in fat_magic
        if universal:
            # Clang's Apple compiler runtime contains multiple Mach-O slices.
            # LLVM ar only accepts a thin library in ADDLIB.
            sliced = scratch / f"{index}-{path.name}"
            subprocess.run(
                ["xcrun", "lipo", str(path), "-thin", arch, "-output", str(sliced)],
                check=True,
            )
            result.append(str(sliced))
        else:
            result.append(archive)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("link_command", type=Path)
    parser.add_argument("llvm_ar", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("driver_flags", type=Path)
    parser.add_argument("target")
    parser.add_argument("--system-runtime", action="store_true")
    options = parser.parse_args()
    out, link_command, llvm_ar, output, driver_flags_file = (
        path.resolve() for path in (options.out, options.link_command, options.llvm_ar,
                                    options.output, options.driver_flags)
    )
    target = options.target
    if options.system_runtime:
        if output.exists():
            raise SystemExit(f"The system runtime package must exclude {output.name}.")
        driver_flags_file.write_text("")
        return
    link_args = shlex.split(link_command.read_text())
    response_files = [arg[1:] for arg in link_args if arg.startswith("@") and arg.endswith(".rsp")]
    if len(response_files) != 1:
        raise SystemExit("Expected one native link response file.")
    native_inputs = shlex.split((out / response_files[0]).read_text())
    apple = target.startswith(("macos-", "ios-"))
    # Reuse the upstream link driver's runtime selection and search paths.
    driver_flags = []
    for arg in link_args:
        if arg.startswith(
            ("--rtlib=", "--unwindlib=", "-Wl,-wrap,", "-Wl,--wrap,", "-Wl,--wrap=")
        ):
            driver_flags.append(arg)
        elif target.startswith("linux-") and arg.startswith("--sysroot="):
            sysroot = (out / arg.removeprefix("--sysroot=")).resolve()
            driver_flags.append(f"--sysroot={sysroot}")
        elif arg.startswith("-L") and len(arg) > 2:
            driver_flags.append(f"-L{(out / arg[2:]).resolve()}")
    if apple:
        arguments = link_args + native_inputs
        for index, arg in enumerate(arguments):
            if arg in ("-framework", "-weak_framework"):
                driver_flags.extend((arg, arguments[index + 1]))
            elif arg.startswith(("-l", "-Wl,-framework,", "-Wl,-weak_framework,")) or arg == "-Wl,-ObjC":
                driver_flags.append(arg)
    driver_flags_file.write_text("".join(f"{flag}\n" for flag in driver_flags))
    archives = list(
        dict.fromkeys(
            arg
            for arg in native_inputs + link_args
            if not arg.startswith("-") and arg.endswith((".a", ".rlib"))
        )
    )
    compiler_objects = [
        arg
        for arg in native_inputs
        if arg.startswith(("obj/build/", "obj/buildtools/")) and arg.endswith(".o")
    ]
    if not target.startswith("ios-") and not any(
        Path(archive).name == "libc++.a" for archive in archives
    ):
        raise SystemExit("The V8 link does not include Chromium's static libc++.")
    if not any(archive.endswith(".rlib") for archive in archives):
        raise SystemExit("The V8 link does not include the V8 Rust dependencies.")

    if apple:
        archives = apple_archives(out, archives, target, driver_flags_file.parent)

    # LLVM ar expands thin archives while creating a regular, relocatable archive.
    mri = [f'CREATE "{output}"']
    mri += [f'ADDLIB "{archive}"' for archive in archives]
    mri += [f'ADDMOD "{obj}"' for obj in compiler_objects]
    mri += ["SAVE", "END", ""]
    subprocess.run([llvm_ar, "-M"], input="\n".join(mri), text=True, cwd=out, check=True)


if __name__ == "__main__":
    main()
