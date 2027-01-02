# SPDX-License-Identifier: Apache-2.0
"""Paired native grouped scans of one immutable three-stripe PAX projection."""

import argparse
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import platform
from statistics import median
import struct
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from column import ROOT, revision
from reader_gate import pinned_reader
from summary import integer, require, sha256
from test_selective import expected_sidecar, sidecar_path, COLUMN_BYTES, HEADER_BYTES
from test_store import write_manifest, write_segment, segment_path, MAX

SOURCE = ROOT / "engine/column/parallel_groups_tool.crk"
THREADS = (1, 4)
PAIRS = 6
SIZES = (8193, 24575, 32769)
WIDTH = 12
THRESHOLDS = (0, 64, 256, 1024)
GROUPS = 16
CYCLES = 64
HEADER = struct.Struct("<4Q")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def batches(sizes=SIZES, width=WIDTH):
    start = 0
    result = []
    for size in sizes:
        result.append([(i * 17 % 1024, i * 31 + i // 257, *range(2, width - 1),
                        (i * 1009 + 1) % 99991) for i in range(start, start + size)])
        start += size
    return result


def oracle(parts):
    result = bytearray()
    for threshold in THRESHOLDS:
        buckets = [[] for _ in range(GROUPS)]
        for part in parts:
            for row in part:
                if row[0] < threshold:
                    buckets[row[1] % GROUPS].append(row[-1])
        for bucket in buckets:
            result.extend(struct.pack("<QQ", len(bucket), sum(bucket)))
    return bytes(result)


def shape(parts):
    return sum((len(rows) + 255) // 256 for rows in parts), sum(map(len, parts))


def publish(root, parts, first=1):
    width = len(parts[0][0])
    entries = []
    for i, rows in enumerate(parts, first):
        entry = write_segment(root, i, 17 * i, rows)
        sidecar_path(root, entry[1]).write_bytes(expected_sidecar(root, entry, width))
        entries.append(entry)
    write_manifest(root, width, entries)
    return entries


def inventory(root):
    return {path.name: digest(path.read_bytes()) for path in sorted(root.iterdir())}


@lru_cache(maxsize=1)
def model():
    parts = batches()
    with TemporaryDirectory() as work:
        root = Path(work)
        publish(root, parts)
        pages, rows = shape(parts)
        return dict(width=WIDTH, segments=list(SIZES), pages=pages, rows=rows,
                    columns=[0, 1, WIDTH - 1], projected_bytes=pages * 3 * COLUMN_BYTES,
                    thresholds=list(THRESHOLDS), groups=GROUPS, cycles=CYCLES,
                    files=inventory(root), result_sha256=digest(oracle(parts) * CYCLES))


def check_effects(tasks):
    names = {"first", "second", "third", "fourth"}
    require(len(tasks) == 4 and {task["task"] for task in tasks} == names, "expected four partitions")
    for task in tasks:
        require(task["runs"] == "pool" and sorted(task["beside"]) == sorted(names - {task["task"]}),
                "unexpected task scheduling eligibility")


def build(compiler, work):
    tasks = json.loads(subprocess.check_output([compiler / "crank", "effects", SOURCE],
                                               timeout=60))["tasks"]
    check_effects(tasks)
    builds = {}
    for n in THREADS:
        out = work / str(n)
        subprocess.run([compiler / "crank", "build", SOURCE, "--target", "native",
                        "--release", "--threads", str(n), "-o", out], timeout=180, check=True)
        facts = json.loads((out / "build.json").read_text())
        binary = (out / "program").read_bytes()
        builds[str(n)] = dict(compile=facts["compile"], clang=facts["clang"],
                              bytes=len(binary), sha256=digest(binary))
        subprocess.run(["clang", "-std=gnu11", "-O1", "-pthread", f"-DUNI_THREADS={n}",
                        out / "module.c", ROOT / "benchmarks/pause_reader.c",
                        "-Wl,--wrap=read", "-lm", "-o", out / "paused"], check=True, timeout=120)
    return tasks, builds


def checks(work):
    for n in THREADS:
        binary = work / str(n) / "program"
        root = work / f"check-{n}"
        root.mkdir()

        def run(answer=None, request=b"\0"):
            p = subprocess.run([binary], cwd=root, input=request, capture_output=True, timeout=30)
            require((p.returncode, p.stdout) == ((1, b"") if answer is None else (0, answer)),
                    f"unexpected result for {n} participants, exit {p.returncode}, {p.stderr[:120]}")

        def expected(parts):
            return HEADER.pack(*shape(parts), 0, 0) + oracle(parts)

        for lengths, width in [([1], 3), ([255, 256, 257], 9), ([1, 257, 3], 1500)]:
            parts = batches(lengths, width)
            publish(root, parts)
            run(expected(parts))
        parts = batches([257, 1, 255, 2], 7)
        entries = publish(root, parts)
        before = expected(parts)
        replacement = root / "replacement"
        replacement.mkdir()
        later = batches([19, 513], 7)
        publish(replacement, later, first=10)
        with pinned_reader(binary.with_name("paused"), root, b"\0", before):
            for path in replacement.iterdir():
                if path.name != "MANIFEST":
                    path.replace(root / path.name)
            (replacement / "MANIFEST").replace(root / "MANIFEST")
        run(expected(later))
        write_manifest(root, 7, entries)
        for request in [b"", b"\0\0", b"\2"]:
            run(request=request)
        last = entries[-1]
        path = segment_path(root, last[1])
        original = path.read_bytes()
        for column in (0, 1, 6, 3):
            data = bytearray(original)
            data[HEADER_BYTES + column * COLUMN_BYTES] ^= 1
            path.write_bytes(data)
            run(before if column == 3 else None)
        # Re-seal the selected CRC so padding itself must be rejected.
        path.write_bytes(original[:-1] + b"\1")
        sidecar = sidecar_path(root, last[1])
        sidecar.write_bytes(expected_sidecar(root, last, 7))
        run()
        path.write_bytes(original)
        sidecar.write_bytes(expected_sidecar(root, last, 7)[:-1])
        run()
        # Exercise the exact projection capacity and reject one extra
        # physical page, including a one-row final segment.
        boundary = [[(0, 7, 1)] * count for count in (65536, 16384)]
        publish(root, boundary)
        run(expected(boundary))
        publish(root, [*boundary, [(0, 7, 1)]])
        run()
        # The checked merge must fail without exposing preceding queries.
        publish(root, [[(0, 1, value)] for value in (MAX, 0, 0, 1)])
        run()
        publish(root, [[(0, 0, MAX), (0, 0, 1)]])
        run()
        print(f"PASS grouped PAX projection and pinned replacement with --threads {n}")


def order(index):
    return THREADS if index % 2 == 0 else THREADS[::-1]


def measure(work, root, n):
    rss = work / "rss"
    binary = work / str(n) / "program"
    start = perf_counter_ns()
    run = subprocess.run(["/usr/bin/time", "-f", "%M", "-o", rss, binary], cwd=root,
                         input=b"\1", check=True, capture_output=True, timeout=60)
    wall_ns = perf_counter_ns() - start
    pages, rows, load_ns, scan_ns = HEADER.unpack_from(run.stdout)
    body = run.stdout[HEADER.size:]
    require(len(body) == CYCLES * len(THRESHOLDS) * GROUPS * 16, "bad output size")
    return dict(threads=n, pages=pages, rows=rows, load_ns=load_ns, scan_ns=scan_ns,
                wall_ns=wall_ns, peak_rss_kib=int(rss.read_text()), result_sha256=digest(body))


def exercise(compiler, work, tasks, builds):
    root = work / "store"
    root.mkdir()
    publish(root, batches())
    fixture = model()
    require(inventory(root) == fixture["files"], "snapshot mismatch before trials")
    trials = [[measure(work, root, n) for n in order(i)] for i in range(PAIRS)]
    require(inventory(root) == fixture["files"], "snapshot changed during trials")
    info = Path("/proc/cpuinfo").read_text().splitlines()
    cpu = next((line.split(":", 1)[1].strip() for line in info if line.startswith("model name")), "unknown")
    return dict(schema=1, engine=revision(ROOT), compiler=revision(compiler), fixture=fixture,
                host=dict(platform=platform.platform(), cpu=cpu, affinity=sorted(os.sched_getaffinity(0))),
                tasks=tasks, builds=builds, trials=trials)


def render(data):
    fixture = model()
    require(data["schema"] == 1 and data["fixture"] == fixture, "unexpected grouped fixture")
    check_effects(data["tasks"])
    host = data["host"]
    require(host["cpu"] and host["platform"] and host["affinity"] and
            host["affinity"] == sorted(set(host["affinity"])), "invalid host")
    for cpu in host["affinity"]:
        integer(cpu, "affinity")
    require(set(data["builds"]) == {"1", "4"}, "missing thread control")
    for n in THREADS:
        build = data["builds"][str(n)]
        flags = build["compile"]
        define = f"-DUNI_THREADS={n}"
        require([f for f in flags if f.startswith("-DUNI_THREADS")] == [define]
                and "-O3" in flags and "-pthread" in flags, "missing native thread flags")
        require(build["clang"] == data["builds"]["1"]["clang"] and
                [f.replace(define, "-DUNI_THREADS=1") for f in flags] == data["builds"]["1"]["compile"],
                "unmatched compiler settings")
        integer(build["bytes"], "program bytes", 1)
        sha256(build["sha256"], "program")
    require(data["builds"]["1"]["sha256"] != data["builds"]["4"]["sha256"], "identical binaries")
    require(len(data["trials"]) == PAIRS, "wrong trial count")
    records = {n: [] for n in THREADS}
    for i, pair in enumerate(data["trials"]):
        require(len(pair) == 2, "incomplete trial")
        for sample, n in zip(pair, order(i), strict=True):
            require(integer(sample["threads"], "threads") == n, "wrong trial order")
            for key in ("rows", "pages", "result_sha256"):
                require(sample[key] == fixture[key], f"grouped scan {key} mismatch")
            for key in ("load_ns", "scan_ns", "wall_ns", "peak_rss_kib"):
                integer(sample[key], key, 1)
            require(sample["load_ns"] + sample["scan_ns"] <= sample["wall_ns"], "impossible stage timings")
            records[n].append(sample)
    queries = CYCLES * len(THRESHOLDS)
    lines = ["### Grouped PAX scans over a pinned projection", "",
             f"{fixture['rows']:,} rows · {fixture['pages']} pages · 3 of {WIDTH} columns · "
             f"{GROUPS} groups · {queries} queries per process · {PAIRS} alternating pairs.",
             f"{host['cpu']} · {len(host['affinity'])} logical CPUs available. "
             "All counts and unsigned sums matched the independent row model.", "",
             "| Participants | Load + CRC ms | Scan µs/query | M rows/s | Process ms | Peak RSS MiB |",
             "|---:|---:|---:|---:|---:|---:|"]
    for n in THREADS:
        group = records[n]
        load, scan, wall = [median(r[field] for r in group) for field in ("load_ns", "scan_ns", "wall_ns")]
        rss = max(r["peak_rss_kib"] for r in group)
        lines.append(f"| {n} | {load/1e6:.3f} | {scan/queries/1e3:.3f} | "
                     f"{fixture['rows']*queries*1e3/scan:.2f} | {wall/1e6:.2f} | {rss/1024:.2f} |")
    ratios = [a["scan_ns"] / b["scan_ns"] for a, b in zip(records[1], records[4], strict=True)]
    lines.extend(["", f"Median paired scan speed with four participants relative to one was "
                  f"{median(ratios):.3f}×. Four finished sooner in {sum(r > 1 for r in ratios)}/{PAIRS} pairs.",
                  "Times are medians. Scans include reduction and result assembly on a reused "
                  "projection. Loading runs once per process. Process time includes startup, output "
                  "and GNU time. The pool setting includes the caller and does not establish overlap."])
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        compiler = args.compiler.resolve()
        tasks, builds = build(compiler, folder)
        checks(folder)
        if args.receipt:
            result = exercise(compiler, folder, tasks, builds)
            print(render(result))
            args.receipt.write_text(json.dumps(result, indent=2) + "\n")
