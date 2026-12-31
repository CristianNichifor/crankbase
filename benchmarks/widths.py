# SPDX-License-Identifier: Apache-2.0
"""Check bounded indexed ingest and last-column projections across snapshot widths."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory

from mvp import HEADER, host, measure
from test_store import expected

WIDTHS = (1, 256, 1024, 1500)
ROWS = 257
REFUSED = 1501


def records(width):
    return [tuple((17 * r + 31 * c + 7) % 1024 for c in range(width)) for r in range(ROWS)]


def request(rows):
    width = len(rows[0])
    record = struct.Struct(f"<{width}Q")
    return HEADER.pack(b"CBI1", width, 0, len(rows), 1) + b"".join(record.pack(*row) for row in rows)


def sizes(width):
    # A fresh store holds one segment with two physical pages and one CRC index.
    return {"MANIFEST": 104, "s0000000000000001": 80 + 2 * 256 * width * 8,
            "c0000000000000001": 68 + 4 * width}


def run_case(work, binaries, width):
    folder = work / str(width)
    folder.mkdir()
    rows = records(width)
    samples = []
    rss = work / "rss"
    measure(samples, "loader", [binaries["loader"]], folder, rss, b"1\n", input=request(rows))
    files = {path.name: path.stat().st_size for path in folder.iterdir()}
    if files != sizes(width):
        raise ValueError(f"unexpected file sizes at width {width}: {files}")
    column = width - 1
    answer = expected([rows], column)
    for name in ("reader", "selective"):
        measure(samples, name, [binaries[name]], folder, rss, answer, input=struct.pack("<H", column))
    return {"width": width, "files": files, "samples": samples}


def check_refusal(work, loader):
    folder = work / "refused"
    folder.mkdir()
    run = subprocess.run([loader], cwd=folder, input=request([tuple(range(REFUSED))]),
                         capture_output=True, timeout=30)
    if run.returncode != 1 or run.stdout or any(folder.iterdir()):
        raise ValueError("out-of-range width must fail without publishing any files")
    return REFUSED


def benchmark(work, binaries):
    return {"engine": os.getenv("ENGINE_REV"), "compiler": os.getenv("COMPILER_REV"),
            "host": host(work), "rows": ROWS, "formula": "(17*r+31*c+7)%1024",
            "binary_sha256": {k: hashlib.sha256(path.read_bytes()).hexdigest()
                              for k, path in binaries.items()},
            "cases": [run_case(work, binaries, width) for width in WIDTHS],
            "refused_width": check_refusal(work, binaries["loader"])}


def render(data):
    if (data["rows"] != ROWS or data["refused_width"] != REFUSED or
            [case["width"] for case in data["cases"]] != list(WIDTHS)):
        raise ValueError("incomplete width sweep")
    lines = ["## Indexed ingest by column count", "",
             "257 rows per store. One fresh process per stage in table order, including startup and exit. "
             "Input generation is excluded. Both readers sum the last column where the key is below 256. "
             "Cache state is uncontrolled. These are single smoke samples.", "",
             "| Columns | Store bytes | Index bytes | Ingest ms / KiB | Strict ms / KiB | Selective ms / KiB |",
             "| ---: | ---: | ---: | ---: | ---: | ---: |"]
    for case in data["cases"]:
        width = case["width"]
        files, samples = case["files"], case["samples"]
        if files != sizes(width) or [s["stage"] for s in samples] != ["loader", "reader", "selective"]:
            raise ValueError("unexpected snapshot layout or stage order")
        answer = expected([records(width)], width - 1).decode("ascii")
        if [s["stdout"] for s in samples] != ["1\n", answer, answer]:
            raise ValueError("width sample differs from oracle")
        if any(type(s[k]) is not int or s[k] <= 0 for s in samples for k in ("elapsed_ns", "peak_rss_kib")):
            raise ValueError("invalid width measurement")
        times = " | ".join(f"{s['elapsed_ns']/1e6:.3f} / {s['peak_rss_kib']:,}" for s in samples)
        lines.append(f"| {width:,} | {sum(files.values()):,} | {files['c0000000000000001']:,} | {times} |")
    lines.extend(["", "Store size includes the index. KiB measures peak process RSS. "
                  "CrankBase rejected 1,501 columns before publication."])
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("loader", "reader", "selective", "receipt"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    binaries = {name: getattr(args, name).resolve() for name in ("loader", "reader", "selective")}
    with TemporaryDirectory() as work:
        result = benchmark(Path(work), binaries)
    report = render(result)
    args.receipt.write_text(json.dumps(result, indent=2) + "\n")
    print(report)
