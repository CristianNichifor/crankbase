# SPDX-License-Identifier: Apache-2.0
"""Compare methods to prepare the same indexed snapshot on one Linux CPU."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile

from trials import replace_once
from mvp import COLUMNS, FULL, PROFILES, ROOT, expected, host, measure, projected, revision

ORDER = ("standalone", "nibble", "integrated", "integrated", "nibble", "standalone")
LEGACY_ORDER = ("standalone", "integrated", "integrated", "standalone")


def reference_loader(work, compiler):
    """Build the same loader with the original four-bit CRC hot loop."""
    src = work / "reference"
    src.mkdir()
    for path in (ROOT / "engine/column").glob("*.crk"):
        shutil.copyfile(path, src / path.name)
    source = src / "encode.crk"
    replace_once(source, "import crc_wide.{TABLE_WORDS, init, update}", "import crc_wide.{TABLE_WORDS}\nimport stripes.{crc}")
    replace_once(source, "update(table, checks[i],", "crc(checks[i],")
    replace_once(source, "    if checks.len != 0 { init(mut table) }", "")
    replace_once(source, "    init(mut table)", "")
    out = work / "nibble"
    subprocess.run([sys.executable, compiler / "crank", "build", src / "loader.crk",
                    "--target", "native", "--release", "--memory-limit", "8MiB", "-o", out],
                   check=True, stdout=sys.stderr, timeout=180)
    return out / "program"


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def trial(mode, work, binaries, prefix, rows):
    samples = []
    rss = work / "rss"
    loader = binaries["nibble" if mode == "nibble" else "loader"]
    with tempfile.TemporaryDirectory(dir=work) as store:
        folder = Path(store)
        for batch in (1, 2):
            # Reuse the generated files. Only the request magic changes.
            with (work / f"batch-{batch}").open("r+b") as stream:
                stream.write(b"CBI1" if mode != "standalone" else b"CBL1")
                stream.seek(0)
                measure(samples, f"load-{batch}", prefix + [loader], folder,
                        rss, f"{batch}\n".encode(), stdin=stream)
        if mode == "standalone":
            measure(samples, "index", prefix + [binaries["indexer"]], folder, rss, b"2\n", input=b"")
        prepare_ns = sum(s["elapsed_ns"] for s in samples)
        for name, column, answer in (("selective", COLUMNS - 1, projected(rows, COLUMNS - 1)),
                                     ("reader", FULL, expected(rows))):
            measure(samples, name, prefix + [binaries[name]], folder, rss, answer,
                    input=struct.pack("<H", column))
        files = {f.name: sha(f) for f in sorted(folder.iterdir())}
    return {"mode": mode, "samples": samples, "prepare_ns": prepare_ns, "sha256": files}


def render(data):
    runs = data["runs"]
    rows = PROFILES[data["profile"]] + 1
    names = {"MANIFEST"} | {f"{kind}{n:016x}" for kind in "sc" for n in (1, 2)}
    order = ORDER if "nibble" in data["binary_sha256"] else LEGACY_ORDER
    if data["columns"] != COLUMNS or tuple(r["mode"] for r in runs) != order or set(runs[0]["sha256"]) != names:
        raise ValueError("unexpected trial order or file set")
    lines = ["## Column · time to prepare an indexed snapshot", "",
             f"{rows - 1:,} rows then one tail row, {COLUMNS:,} columns. Each trial starts empty. "
             "Totals include both durable loads and any standalone build. "
             "Generation, verification and file hashing are separate.", "",
             "| Method | First batch ms | Append ms | Rebuild ms | Prepare ms | Peak RSS KiB | First projection ms |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    answers = [projected(rows, COLUMNS - 1).decode(), expected(rows).decode()]
    if order == ORDER:
        lines[2] += " Nibble uses the original four-bit CRC during load. Integrated uses eight bytes per update."
    for run in runs:
        samples = run["samples"]
        rebuild = run["mode"] == "standalone"
        stages = ["load-1", "load-2"] + (["index"] if rebuild else [])
        if ([s["stage"] for s in samples] != stages + ["selective", "reader"] or
                [s["stdout"] for s in samples] != ["1\n", "2\n"] + (["2\n"] if rebuild else []) + answers or
                run["sha256"] != runs[0]["sha256"]):
            raise ValueError("indexed snapshots or query results differ")
        times = [s["elapsed_ns"] for s in samples[:-2]]
        if (sum(times) != run["prepare_ns"] or
                any(type(s[k]) is not int or s[k] <= 0 for s in samples for k in ("elapsed_ns", "peak_rss_kib"))):
            raise ValueError("inconsistent ingest measurements")
        peak = max(s["peak_rss_kib"] for s in samples[:-2])
        index = f"{times[2]/1e6:.3f}" if rebuild else "—"
        lines.append(f"| {run['mode']} | {times[0]/1e6:.3f} | {times[1]/1e6:.3f} | "
                     f"{index} | {sum(times)/1e6:.3f} | {peak:,} | {samples[-2]['elapsed_ns']/1e6:.3f} |")
    lines.extend(["", "All five file hashes match across trials. Both readers match the oracle. "
                  "The first projection runs before the strict reader. Two trials per method on one CPU with uncontrolled caches.", ""])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    args = parser.parse_args()
    binaries = {name: args.bin_dir.resolve() / name / "program"
                for name in ("loader", "reader", "selective", "indexer")}
    cpu = min(os.sched_getaffinity(0))
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        subprocess.run([sys.executable, ROOT / "benchmarks/mvp.py", "--generate",
                        "--profile", args.profile], cwd=work, check=True)
        binaries["nibble"] = reference_loader(work, args.compiler)
        data = {"engine": revision(ROOT), "compiler": revision(args.compiler), "host": host(work),
                "cpu": cpu, "profile": args.profile, "columns": COLUMNS,
                "binary_sha256": {name: sha(path) for name, path in binaries.items()},
                "runs": [trial(mode, work, binaries, ["taskset", "-c", str(cpu)],
                               PROFILES[args.profile] + 1) for mode in ORDER]}
    report = render(data)
    args.receipt.write_text(json.dumps(data, indent=2) + "\n")
    print(report)


if __name__ == "__main__":
    main()
