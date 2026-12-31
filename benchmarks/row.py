# SPDX-License-Identifier: Apache-2.0
"""Measure fresh-process durable row writes, reads, and exact retries."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import platform
import random
import struct
import subprocess
import sys
import tempfile
import time

from column import revision
from mvp import host
from test_row import checksum, expected_output, frame, word

ROOT = Path(__file__).resolve().parents[1]
PROFILES = {"smoke": 8, "sample": 128}
FLAGS = ["--target", "native", "--release", "--memory-limit", "1MiB"]


def build(compiler, work, name):
    out = work / f"build-{name}"
    command = [sys.executable, compiler / "crank", "build", f"engine/row/{name}.crk",
               *FLAGS, "-o", out]
    subprocess.run(command, cwd=ROOT, check=True, stdout=sys.stderr, timeout=180)
    binary = out / "program"
    return binary, {"flags": FLAGS, "bytes": binary.stat().st_size,
                    "sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}


def run(binary, folder, data, expected):
    start = time.perf_counter_ns()
    result = subprocess.run([binary], cwd=folder, input=data, capture_output=True, timeout=30)
    elapsed = time.perf_counter_ns() - start
    if result.returncode != 0 or result.stdout != expected:
        raise ValueError(f"{binary.name}: status {result.returncode}, expected {expected!r}, "
                         f"got {result.stdout!r}, stderr {result.stderr[:200]!r}")
    return elapsed, result.stdout.decode("ascii").strip()


def percentiles(values):
    return {f"p{p}": sorted(values)[math.ceil(p * len(values) / 100) - 1]
            for p in (50, 95, 99)}


def workload(count):
    """Identical input frames for fresh writers and persistent sessions."""
    rng = random.Random(0xCB06)
    for sequence in range(1, count + 1):
        key, value = rng.randrange(16), rng.getrandbits(64)
        rows = [(key, value, False)]
        yield rows, frame(sequence, sequence, rows)


def benchmark(compiler, profile, work):
    writer, writer_build = build(compiler, work, "writer")
    reader, reader_build = build(compiler, work, "reader")
    folder = work / "store"
    folder.mkdir()
    history, encoded_frames, writes, reads, retries, outputs = [], [], [], [], [], []
    for sequence, (rows, encoded) in enumerate(workload(PROFILES[profile]), 1):
        key = rows[0][0]
        elapsed, output = run(writer, folder, encoded, f"{sequence}\n".encode())
        writes.append(elapsed)
        encoded_frames.append(encoded)
        history.append(rows)
        expected = expected_output(history, key, sequence)
        elapsed, read_output = run(reader, folder, word(key) + word(sequence), expected)
        reads.append(elapsed)
        elapsed, retry_output = run(writer, folder, encoded, f"{sequence}\n".encode())
        retries.append(elapsed)
        outputs.append({"sequence": sequence, "key": key, "write": output, "read": read_output,
                        "exact_retry": retry_output})
    wal = (folder / "ROW.WAL").read_bytes()
    manifest = (folder / "ROW.MANIFEST").read_bytes()
    if wal != b"".join(encoded_frames) or len(manifest) != 48:
        raise ValueError("retry changed WAL bytes or manifest size")
    if struct.unpack_from("<QQQQQ", manifest) != (
        0x314D4252, 1, len(wal), PROFILES[profile], checksum(wal),
    ) or struct.unpack_from("<Q", manifest, 40)[0] != checksum(manifest[:40]):
        raise ValueError("final manifest does not describe the verified WAL")
    report = {"profile": profile, "commits": PROFILES[profile], "seed": "0xCB06",
              "hot_keys": 16, "engine": revision(ROOT), "compiler": revision(compiler),
              "host": host(work), "builds": {"writer": writer_build, "reader": reader_build},
              "outputs": outputs, "durations_ns": {"write": writes, "fresh_read": reads,
                                                       "exact_retry": retries},
              "store_sha256": {"ROW.WAL": hashlib.sha256(wal).hexdigest(),
                               "ROW.MANIFEST": hashlib.sha256(manifest).hexdigest()},
              "store_bytes": {"ROW.WAL": len(wal), "ROW.MANIFEST": len(manifest)},
              "scope": "Each duration is one fresh native process, including startup, durable "
                       "filesystem work for writes, and exit. Retries replay the identical frame."}
    if profile == "sample":
        report["nearest_rank_percentiles_ns"] = {
            name: percentiles(values) for name, values in
            (("write", writes), ("fresh_read", reads), ("exact_retry", retries))
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", required=True, type=Path, help="Crank checkout directory")
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    args = parser.parse_args()
    if platform.system() != "Linux":
        parser.error("requires Linux")
    with tempfile.TemporaryDirectory(prefix="cb-row-bench-") as temporary:
        print(json.dumps(benchmark(args.compiler.resolve(), args.profile, Path(temporary)), indent=2))


if __name__ == "__main__":
    main()
