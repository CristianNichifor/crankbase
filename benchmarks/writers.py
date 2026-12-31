# SPDX-License-Identifier: Apache-2.0
"""Check bounded writers on fresh Linux stores. File reads and timings run separately."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import time

from mvp import ROOT, host, revision
from test_loader import request
from test_row import checksum, frame, word
from test_store import expected, FULL

WIDTH = 1500
APPENDS = 4
FRAMES = 128
BINARIES = ("column", "loader", "reader", "automatic", "session", "hybrid", "hotreader", "seal")


def check_hashes(actual, names):
    if (not isinstance(actual, dict) or set(actual) != set(names) or
            any(not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value)
                for value in actual.values())):
        raise ValueError("unexpected file names or invalid SHA-256")


def validate_context(data, binaries):
    for name in ("engine", "compiler"):
        rev = data.get(name)
        if (not isinstance(rev, dict) or not isinstance(rev.get("commit"), str) or
                not re.fullmatch("[0-9a-f]{40}", rev["commit"]) or type(rev.get("dirty")) is not bool):
            raise ValueError(f"invalid {name} revision")
    info = data.get("host")
    fields = ("platform", "machine", "cpu", "filesystem", "python", "clang", "cache")
    if (not isinstance(info, dict) or type(info.get("engine_threads")) is not int or
            info["engine_threads"] != 1 or
            any(not isinstance(info.get(k), str) or not info[k].strip() for k in fields)):
        raise ValueError("invalid benchmark host")
    check_hashes(data.get("binary_sha256"), binaries)


def row_store(records):
    """Reconstruct both committed files from the independent frame model."""
    wal = b"".join(records)
    body = struct.pack("<5Q", 0x314D4252, 1, len(wal), FRAMES, checksum(wal))
    manifest = body + word(checksum(body))
    return {"wal_bytes": len(wal), "wal_sha256": hashlib.sha256(wal).hexdigest(),
            "manifest_bytes": len(manifest), "manifest_sha256": hashlib.sha256(manifest).hexdigest()}


def writer_records():
    return [frame(i, i, [(i, i * 5, False)]) for i in range(1, FRAMES + 1)]


def invoke(binary, folder, data, answer=None):
    start = time.perf_counter_ns()
    run = subprocess.run([binary], cwd=folder, input=data, capture_output=True, timeout=60, check=True)
    elapsed = time.perf_counter_ns() - start
    if answer is not None and run.stdout != answer:
        raise ValueError(f"{binary.name} output differs from model")
    return elapsed, run


def digests(folder):
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in folder.iterdir()}


def column(work, bins):
    # Start with a published page, then append four one-row segments.
    batches = [[tuple(range(WIDTH))] * 256] + [[(i,) * WIDTH] for i in range(1, APPENDS + 1)]
    packets = [b"CBI1" + request(i, rows)[4:] for i, rows in enumerate(batches, 1)]
    answer = expected(batches, FULL)
    stats = {}
    baseline = None
    for name in ("loader", "column"):
        traced = work / name
        subprocess.run(["clang", "-O2", "-std=gnu11", bins[name].parent / "module.c",
                        ROOT / "benchmarks/read_trace.c", "-Wl,--wrap=read,--wrap=pread,--wrap=pread64",
                        "-lm", "-o", traced], check=True, timeout=180)
        requests = [(packet, f"{i}\n".encode()) for i, packet in enumerate(packets[1:], 2)]
        if name == "column":
            requests = [(b"".join(packets[1:]), b"".join(word(i) for i in range(2, APPENDS + 2)))]
        for exe in (bins[name], traced):
            with tempfile.TemporaryDirectory(dir=work) as directory:
                folder = Path(directory)
                invoke(bins["loader"], folder, packets[0], b"1\n")
                elapsed = read_bytes = 0
                for packet, reply in requests:
                    duration, run = invoke(exe, folder, packet, reply)
                    elapsed += duration
                    if exe == traced:
                        match = re.fullmatch(rb"calls=([0-9]+) bytes=([0-9]+)\n", run.stderr)
                        if not match:
                            raise ValueError("missing read trace")
                        read_bytes += int(match[2])
                if exe == traced:
                    stats[name]["file_bytes_read"] = read_bytes
                else:
                    stats[name] = {"elapsed_ns": elapsed}
                invoke(bins["reader"], folder, struct.pack("<H", FULL), answer)
                files = digests(folder)
                if baseline is None:
                    baseline = files
                if files != baseline:
                    raise ValueError("Column snapshots differ")
    stats["sha256"] = baseline
    return stats


def row(work, bins):
    records = writer_records()
    data = b"".join(word(len(f)) + f for f in records)
    stats = {}
    for name in ("session", "automatic"):
        folder = work / name
        folder.mkdir()
        elapsed, run = invoke(bins[name], folder, data)
        replies = struct.unpack(f"<{FRAMES}Q", run.stdout)
        if (folder / "ROW.WAL").read_bytes() != b"".join(records):
            raise ValueError("Row log differs from input")
        stats[name] = {"elapsed_ns": elapsed, "sequences": replies, "sha256": digests(folder)}
    return stats


def hybrid(work, bins):
    folder = work / "tail"
    folder.mkdir()
    stats = []
    wal = payload = b""
    previous = 0
    for end in (1, 17, 255, 256):
        packet = b"CBH1" + request(end, [(end,) * WIDTH] * (end - previous))[4:]
        elapsed, _ = invoke(bins["hybrid"], folder, packet, f"{end}\n".encode())
        wal += packet
        payload += packet[20:]
        if (folder / "HYBRID.WAL").read_bytes() != wal:
            raise ValueError("Hybrid WAL differs from batches")
        invoke(bins["hotreader"], folder, b"", payload)
        stats.append({"rows": end, "wal_bytes": len(wal), "elapsed_ns": elapsed,
                      "manifest_bytes": (folder / "HYBRID.MANIFEST").stat().st_size})
        previous = end
    invoke(bins["seal"], folder, b"", struct.pack("<4sHHIQ", b"CBI1", WIDTH, 0, 256, 256) + payload)
    return stats


def groups(replies, limit):
    if not isinstance(replies, (tuple, list)) or len(replies) != FRAMES:
        raise ValueError("missing replies")
    at = count = 0
    while at < FRAMES:
        end = replies[at]
        if (type(end) is not int or not at < end <= min(at + limit, FRAMES)
                or any(type(seq) is not int or seq != end for seq in replies[at:end])):
            raise ValueError("invalid group acknowledgement")
        count += 1
        at = end
    return count


def render(data):
    validate_context(data, BINARIES)
    col, rows, tail = data["column"], data["row"], data["hybrid"]
    names = {"MANIFEST"} | {f"{prefix}{i:016x}" for prefix in "sc" for i in range(1, APPENDS + 2)}
    check_hashes(col.get("sha256"), names)
    samples = [col["loader"], col["column"], rows["session"], rows["automatic"], *tail]
    if any(type(s["elapsed_ns"]) is not int or s["elapsed_ns"] <= 0 for s in samples):
        raise ValueError("invalid writer timing")
    metadata = sum(72 + 32 * n for n in range(1, APPENDS + 1))
    segment = 80 + 256 * WIDTH * 8
    for name, count in (("column", 1), ("loader", sum(range(1, APPENDS + 1)))):
        if type(col[name]["file_bytes_read"]) is not int or col[name]["file_bytes_read"] != metadata + count * segment:
            raise ValueError("Column file reads differ from the expected validation passes")
    store = row_store(writer_records())
    expected_files = {"ROW.WAL": store["wal_sha256"], "ROW.MANIFEST": store["manifest_sha256"]}
    if any(rows[name]["sha256"] != expected_files for name in ("session", "automatic")):
        raise ValueError("Row WAL or manifest differs from the workload")
    if [t["rows"] for t in tail] != [1, 17, 255, 256]:
        raise ValueError("wrong Hybrid tail sizes")
    for i, t in enumerate(tail, 1):
        if (any(type(t[k]) is not int for k in ("rows", "wal_bytes", "manifest_bytes")) or
                t["wal_bytes"] != i * 20 + t["rows"] * WIDTH * 8 or t["manifest_bytes"] != 64):
            raise ValueError("wrong Hybrid footprint")
    lines = ["## Bounded writers", "", "| Path | Elapsed ms | Work verified |", "| --- | ---: | --- |"]
    for name, label in (("loader", "Column · fresh processes"), ("column", "Column · one session")):
        lines.append(f"| {label} | {col[name]['elapsed_ns']/1e6:.3f} | {col[name]['file_bytes_read']:,} file bytes read |")
    for name, label, limit in (("session", "Row · individual commits", 1), ("automatic", "Row · automatic groups", 16)):
        count = groups(rows[name]["sequences"], limit)
        lines.append(f"| {label} | {rows[name]['elapsed_ns']/1e6:.3f} | {FRAMES} frames in {count} commits |")
    lines.extend(["", "Column appends four individual wide rows after a full page. Separate builds count "
                  "regular-file bytes including manifests. Both paths produce identical files. Row sends "
                  "128 pipelined frames and checks both committed files against the independent model. "
                  "Each time covers one complete trial including process startup and exit. "
                  "Group counts reflect this trial only.", "",
                  "### Hybrid · 1,500 columns", "", "| Committed rows | WAL bytes | Manifest bytes | Latest append ms |",
                  "| ---: | ---: | ---: | ---: |"])
    for t in tail:
        lines.append(f"| {t['rows']} | {t['wal_bytes']:,} | {t['manifest_bytes']} | {t['elapsed_ns']/1e6:.3f} |")
    lines.extend(["", "File lengths exclude filesystem allocation and sync traffic. Each stage reopens and "
                  "checks the full committed prefix. A full tail exports one indexed page request.", ""])
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    binaries = {name: args.bin_dir.resolve() / name / "program" for name in BINARIES}
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        result = {"engine": revision(ROOT), "compiler": revision(args.compiler), "host": host(root),
                  "binary_sha256": {k: hashlib.sha256(v.read_bytes()).hexdigest() for k, v in binaries.items()},
                  "column": column(root, binaries), "row": row(root, binaries), "hybrid": hybrid(root, binaries)}
    report = render(result)
    args.receipt.write_text(json.dumps(result, indent=2) + "\n")
    print(report)
