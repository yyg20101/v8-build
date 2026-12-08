"""Check Android ELF program headers produced by llvm-readelf -lW."""

import argparse
import json
from pathlib import Path
import re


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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("machine")
    parser.add_argument("page_size", type=int, choices=(4096, 16384))
    parser.add_argument("--load-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(check_elf(args.report.read_text(), args.machine, args.page_size, not args.load_only)))
