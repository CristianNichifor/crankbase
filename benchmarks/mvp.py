# SPDX-License-Identifier: Apache-2.0
"""Verify a two-batch Column snapshot and report fresh-process measurements on Linux."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import select
import struct
import subprocess
import sys
import tempfile
import time

from column import revision
from oracle import COLUMNS, PERIOD, expected

ROOT = Path(__file__).resolve().parents[1]
PROFILES = {"smoke": 256, "chunk": 65_536}
FULL = 0xFFFF
HEADER = struct.Struct("<4sHHIQ")
ROW = struct.Struct(f"<{COLUMNS}Q")


def generate(first):
    """Write CBL1 requests, recycling at most one period of row-major data."""
    for batch, start, count in ((1, 0, first), (2, first, 1)):
        with Path(f"batch-{batch}").open("xb") as stream:
            stream.write(HEADER.pack(b"CBL1", COLUMNS, 0, count, batch))
            block = bytearray(min(PERIOD, count) * ROW.size)
            for i in range(min(PERIOD, count)):
                key = 17 * (start + i) + 7
                ROW.pack_into(block, i * ROW.size, *((key + 31 * c) % PERIOD for c in range(COLUMNS)))
            for offset in range(0, count, PERIOD):
                stream.write(memoryview(block)[:(count - offset) * ROW.size])


def projected(rows, column):
    selected = total = 0
    for r in range(rows):
        if (17 * r + 7) % 1024 < 256:
            selected += 1
            total += (17 * r + 31 * column + 7) % 1024
    distinct = rows + (selected if column else 0)
    fields = rows, selected, total, rows, selected, rows * COLUMNS - distinct
    return "".join(f"{n}\n" for n in fields).encode("ascii")


def build(compiler, work, name, limit):
    target = work / name
    flags = ["--target", "native", "--release", "--memory-limit", limit]
    command = [sys.executable, compiler / "crank", "build", f"engine/column/{name}.crk",
               *flags, "-o", target]
    start = time.perf_counter_ns()
    subprocess.run(command, cwd=ROOT, check=True, stdout=sys.stderr, timeout=180)
    elapsed = time.perf_counter_ns() - start
    binary = target / "program"
    return {"flags": flags, "build_ns": elapsed, "bytes": binary.stat().st_size,
            "sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}


def measure(samples, name, command, folder, rss, answer, **source):
    command = ["/usr/bin/time", "-f", "%M %I %O", "-o", rss, *command]
    output = subprocess.PIPE if answer is not None else subprocess.DEVNULL
    start = time.perf_counter_ns()
    run = subprocess.run(command, cwd=folder, stdout=output, stderr=subprocess.PIPE,
                         timeout=1800, **source)
    elapsed = time.perf_counter_ns() - start
    if run.returncode or run.stdout != answer:
        raise ValueError(f"{name}: status {run.returncode}, expected {answer!r}, "
                         f"got {run.stdout!r}, stderr {run.stderr[:240]!r}")
    peak, inputs, outputs = map(int, rss.read_text().split())
    samples.append({"stage": name, "elapsed_ns": elapsed, "peak_rss_kib": peak,
                    "fs_inputs": inputs, "fs_outputs": outputs,
                    "stdout": None if answer is None else run.stdout.decode("ascii")})


def snapshot(folder, generation):
    manifest = (folder / "MANIFEST").read_bytes()
    if struct.unpack_from("<Q", manifest, 56)[0] != generation:
        raise ValueError("unexpected manifest generation")
    names = {"MANIFEST"}
    for index in range(generation):
        ident = struct.unpack_from("<Q", manifest, 72 + 32 * index)[0]
        names.add(f"s{ident:016x}")
    if {path.name for path in folder.iterdir()} != names:
        raise ValueError("unexpected files in benchmark store")
    files = {name: (folder / name).stat().st_size for name in sorted(names)}
    return {"generation": generation, "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "files": files, "snapshot_bytes": sum(files.values())}


def host(work):
    info = Path("/proc/cpuinfo").read_text().split("\n\n")[0]
    cpu = {k.strip(): v.strip() for k, v in (line.split(":", 1) for line in info.splitlines()
                                             if ":" in line)}
    return {
        "platform": platform.platform(), "machine": platform.machine(),
        "cpu": cpu.get("model name"), "features": cpu.get("flags", cpu.get("Features")),
        "filesystem": subprocess.check_output(["stat", "-f", "-c", "%T", work], text=True).strip(),
        "python": platform.python_version(),
        "clang": subprocess.check_output(["clang", "--version"], text=True).splitlines()[0],
        "engine_threads": 1, "cache": "uncontrolled, no eviction between stages",
    }


@contextmanager
def paused_reader(work, folder, rows, evidence):
    """Run the same generated C with a test-only delay on its first file read."""
    binary = work / "paused"
    evidence["flags"] = ["-std=gnu11", "-O3", "-Wl,--wrap=read", "-lm"]
    subprocess.run(["clang", "-std=gnu11", "-O3", work / "reader/module.c",
                    ROOT / "benchmarks/pause_reader.c", "-Wl,--wrap=read", "-lm",
                    "-o", binary], check=True, timeout=180)
    gate, release = os.pipe()
    with os.fdopen(gate, "rb") as control, os.fdopen(release, "wb", buffering=0) as go:
        with subprocess.Popen([binary], cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, pass_fds=(control.fileno(),),
                              env={**os.environ, "CB_TEST_GATE": str(gate)}) as reader:
            try:
                reader.stdin.write(struct.pack("<H", FULL))
                reader.stdin.close()
                reader.stdin = None
                if not select.select([reader.stderr], [], [], 30)[0] or reader.stderr.read(1) != b"P":
                    raise RuntimeError("reader did not reach manifest read")
                yield
                go.write(b"R")
                data, error = reader.communicate(timeout=1800)
                if reader.returncode or data != expected(rows):
                    raise RuntimeError(f"pinned reader diverged: {data!r}, {error[:240]!r}")
                evidence.update(generation=1, verified_rows_after_append=rows, stdout=data.decode("ascii"))
            finally:
                if reader.poll() is None:
                    reader.kill()
                    reader.wait()


def benchmark(compiler, profile, work):
    first = PROFILES[profile]
    folder = work / "store"
    folder.mkdir()
    samples = []
    rss = work / "rss"
    report = {
        "profile": profile, "engine": revision(ROOT), "compiler": revision(compiler),
        "host": host(work), "samples": samples,
        "dataset": {"seed": 7, "formula": "(17*r + 31*c + 7) % 1024", "columns": COLUMNS,
                    "batch_rows": [first, 1], "batch_ids": [1, 2],
                    "logical_bytes": (first + 1) * ROW.size},
        "scope": "Wall time includes GNU time, process startup and exit. Generation writes "
                 "input files. Load and append include validation, publication and sync. "
                 "Each read includes reopen, snapshot verification, query and output.",
        "unmeasured": ["instructions", "stack peak", "device I/O", "isolated sync latency"],
        "builds": {name: build(compiler, work, name, limit)
                   for name, limit in (("loader", "8MiB"), ("reader", "4MiB"))},
    }
    measure(samples, "generate", [sys.executable, Path(__file__).resolve(), "--generate",
                                  "--profile", profile], work, rss, b"")
    report["input_bytes"] = sum((work / f"batch-{i}").stat().st_size for i in (1, 2))

    def load(stage, batch, answer):
        with (work / f"batch-{batch}").open("rb") as stream:
            measure(samples, stage, [work / "loader/program"], folder, rss, answer, stdin=stream)

    def reopen(rows, phase):
        for column in (FULL, 0, 1, COLUMNS - 1):
            name = "checksum" if column == FULL else f"projection_{column}"
            answer = expected(rows) if column == FULL else projected(rows, column)
            measure(samples, f"{phase}_{rows}_{name}", [work / "reader/program"], folder,
                    rss, answer, input=struct.pack("<H", column))

    load("load", 1, b"1\n")
    initial = snapshot(folder, 1)
    reopen(first, "reopen")
    report["pinned_reader"] = {}
    with paused_reader(work, folder, first, report["pinned_reader"]):
        load("append_discard_ack", 2, None)
    appended = snapshot(folder, 2)
    reopen(first + 1, "before_retry")
    manifest = folder / "MANIFEST"
    with manifest.open("rb") as pinned:
        load("retry_append", 2, b"2\n")
        retried = snapshot(folder, 2)
        if appended != retried or pinned.read() != manifest.read_bytes() or not os.path.samefile(manifest, pinned.fileno()):
            raise ValueError("retry changed the published snapshot")
    report["snapshots"] = {"load": initial, "append": appended, "retry": retried}
    reopen(first + 1, "after_retry")

    # A separate page excludes every row, with keys exactly at
    # the threshold and maximal unsigned payloads. A stale selection would overflow the projection.
    excluded = work / "excluded"
    excluded.mkdir()
    payload = HEADER.pack(b"CBL1", COLUMNS, 0, 256, 1)
    payload += ROW.pack(256, *([2**64 - 1] * (COLUMNS - 1))) * 256
    measure(samples, "excluded_load", [work / "loader/program"], excluded, rss,
            b"1\n", input=payload)
    answer = f"256\n0\n0\n256\n0\n{256 * (COLUMNS - 1)}\n".encode()
    for col in (0, 1, COLUMNS - 1):
        measure(samples, f"excluded_projection_{col}", [work / "reader/program"],
                excluded, rss, answer, input=struct.pack("<H", col))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--generate", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.generate:
        generate(PROFILES[args.profile])
        return
    if not args.compiler or platform.system() != "Linux":
        parser.error("requires Linux and --compiler DIR")
    with tempfile.TemporaryDirectory() as work:
        print(json.dumps(benchmark(args.compiler.resolve(), args.profile, Path(work)), indent=2))


if __name__ == "__main__":
    main()
