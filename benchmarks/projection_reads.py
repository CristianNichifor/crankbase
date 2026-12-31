# SPDX-License-Identifier: Apache-2.0
"""Count regular-file reads separately from timing the release executables."""

import re
import struct
import subprocess

from mvp import ROOT, measure, projected
from oracle import COLUMNS


def trace(work, folder, name, rows, column):
    binary = work / f"trace-{name}"
    subprocess.run(["clang", "-O2", "-std=gnu11", work / name / "module.c",
                    ROOT / "benchmarks/read_trace.c", "-Wl,--wrap=read,--wrap=pread,--wrap=pread64",
                    "-lm", "-o", binary], check=True, timeout=180)
    result = subprocess.run([binary], cwd=folder, input=struct.pack("<H", column),
                            capture_output=True, timeout=180, check=True)
    stats = re.fullmatch(rb"calls=([0-9]+) bytes=([0-9]+)\n", result.stderr)
    if not stats or result.stdout != projected(rows, column):
        raise ValueError(f"{name} read trace or result mismatch")
    return {"calls": int(stats[1]), "bytes": int(stats[2])}


def index_and_check(work, folder, prefix, rows, samples):
    measure(samples, "index", prefix + [work / "indexer/program"], folder, work / "rss", b"2\n", input=b"")
    indexes = sum(f.stat().st_size for f in folder.glob("c*"))
    if indexes != 2 * (68 + COLUMNS * 4):
        raise ValueError("unexpected CRC index size")
    # Both profiles have a whole number of full pages and one single-row tail.
    pages = (rows + 255) // 256
    metadata = 136 + 2 * 80
    strict = trace(work, folder, "reader", rows, COLUMNS - 1)
    selective = trace(work, folder, "selective", rows, COLUMNS - 1)
    if strict["bytes"] != metadata + pages * COLUMNS * 2048:
        raise ValueError(f"strict byte count differs from layout: {strict}")
    if selective["bytes"] != metadata + indexes + pages * 2 * 2048:
        raise ValueError(f"selective byte count differs from layout: {selective}")
    return {"index_bytes": indexes, "index_ns": samples[-1]["elapsed_ns"],
            "reader": strict, "selective": selective}
