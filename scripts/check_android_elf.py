"""Check Android ELF headers and the Magma consumer's runtime ABI."""

import argparse
import json
from pathlib import Path
import re


MAGMA_EXPORT = "magma_v8_smoke"
ALLOCATOR_EXPORT = re.compile(
    r"(?:malloc|free|calloc|realloc(?:array)?|aligned_alloc|memalign|posix_memalign|"
    r"valloc|pvalloc|malloc_usable_size|_Zn[aw][mj].*|_Zd[al]Pv.*)"
)


def page_alignment(report, page_size, require_relro=True):
    loads, relro = [], []
    for line in report.splitlines():
        columns = line.split()
        if not columns or columns[0] not in ("LOAD", "GNU_RELRO"):
            continue
        offset, address, _, _, memory_size = (int(value, 16) for value in columns[1:6])
        segment = {
            "offset": offset, "address": address, "memorySize": memory_size,
            "alignment": int(columns[-1], 16),
        }
        if columns[0] == "LOAD":
            loads.append(segment)
        else:
            segment["endAddress"] = address + memory_size
            relro.append(segment)
    if not loads or any(
        load["alignment"] != page_size or (load["address"] - load["offset"]) % page_size for load in loads
    ):
        raise ValueError(f"PT_LOAD alignment or address/offset congruence failed at {page_size} bytes")
    if require_relro and (not relro or any(
        not segment["memorySize"] or segment["endAddress"] % page_size for segment in relro
    )):
        raise ValueError(f"GNU_RELRO must end on a {page_size}-byte boundary, got "
                         f"{[hex(segment['endAddress']) for segment in relro]}")
    return {"pageSize": page_size, "ptLoad": loads, "gnuRelro": relro}


def check_elf(report, machine, page_size, require_relro=True):
    if not re.search(rf"^[ \t]*Machine:[ \t]+{re.escape(machine)}[ \t]*$", report, re.MULTILINE):
        raise ValueError(f"Expected an Android ELF for {machine}")
    return page_alignment(report, page_size, require_relro)


def check_magma_elf(report, machine):
    unwind = {"AArch64": ".eh_frame", "ARM": ".ARM.exidx"}[machine]
    alignment = check_elf(report, machine, 16384 if machine == "AArch64" else 4096)
    sections = {
        name: int(size, 16) for name, size in re.findall(
            r"^\s*\[\s*\d+\]\s+(\.\S+)\s+\S+\s+[0-9a-f]+\s+[0-9a-f]+\s+([0-9a-f]+)\b",
            report, re.MULTILINE | re.IGNORECASE,
        )
        if name in (".text", ".rodata", ".eh_frame", ".ARM.exidx")
    }
    for name in (unwind, ".text", ".rodata"):
        if not sections.get(name):
            raise ValueError(f"{machine}: missing or empty {name} in the Magma consumer ELF")

    exports = []
    in_dynamic_table = False
    for line in report.splitlines():
        if line.startswith("Symbol table "):
            in_dynamic_table = line.startswith("Symbol table '.dynsym'")
        columns = line.split(maxsplit=7)
        if not in_dynamic_table or len(columns) != 8 or not re.fullmatch(r"\d+:", columns[0]):
            continue
        _, _, _, kind, bind, visibility, index, name = columns
        if index == "UND" or bind not in ("GLOBAL", "WEAK", "UNIQUE", "GNU_UNIQUE") or (
            visibility not in ("DEFAULT", "PROTECTED")
        ):
            continue
        symbol = name.split()[0].split("@", 1)[0]
        if ALLOCATOR_EXPORT.fullmatch(symbol):
            raise ValueError(f"Allocator interceptor is exported by the Magma consumer: {symbol}")
        exports.append((kind, bind, visibility, symbol))
    if exports != [("FUNC", "GLOBAL", "DEFAULT", MAGMA_EXPORT)]:
        raise ValueError(f"Expected only {MAGMA_EXPORT} as a Magma dynamic export, got {exports}")
    return {**alignment, "sectionBytes": sections, "dynamicExports": [MAGMA_EXPORT]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("machine")
    parser.add_argument("page_size", type=int, choices=(4096, 16384))
    parser.add_argument("--load-only", action="store_true")
    parser.add_argument("--magma", action="store_true", help="Also validate Magma ELF sections and exports")
    args = parser.parse_args()
    report = args.report.read_text()
    if args.magma:
        if args.load_only or (args.machine, args.page_size) not in (("AArch64", 16384), ("ARM", 4096)):
            parser.error("Magma requires AArch64/16384 or ARM/4096 and GNU_RELRO")
        result = check_magma_elf(report, args.machine)
    else:
        result = check_elf(report, args.machine, args.page_size, not args.load_only)
    print(json.dumps(result))
