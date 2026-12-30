# SPDX-License-Identifier: Apache-2.0
"""Check a native Column build and optionally time paired whole processes."""

import argparse
import hashlib
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time

from oracle import COLUMNS, INVALID_INPUTS, VALID_ROWS, expected

ROOT = Path(__file__).resolve().parents[1]
PROFILES = {"smoke": 257, "chunk": 65_537, "full": 100_000_000}
PAGE_BYTES = 256 * COLUMNS * 8
FLAGS = ["--target", "native", "--release", "--memory-limit", str(PAGE_BYTES)]


def revision(directory):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=directory, text=True).strip()

    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


def verify(command, data, answer):
    start = time.perf_counter_ns()
    run = subprocess.run(command, input=data, capture_output=True, timeout=1800)
    elapsed = time.perf_counter_ns() - start
    if answer is None:
        ok = run.returncode == 1 and not run.stdout
    else:
        ok = run.returncode == 0 and run.stdout == answer
    if not ok:
        raise ValueError(f"{command} input {data!r}, exit {run.returncode}, expected {answer!r}, "
                         f"got {run.stdout[:240]!r}, stderr {run.stderr[:240]!r}")
    return elapsed


def run(args, folder):
    rows = PROFILES[args.profile]
    roots = {"engine": ROOT}
    if args.baseline:
        roots["baseline"] = args.baseline.resolve()
    cases = [n for n in VALID_ROWS if n <= rows]
    if rows not in cases:
        cases.append(rows)
    answers = {n: expected(n) for n in cases}
    result = {
        "compiler": revision(args.compiler), "flags": FLAGS,
        "platform": platform.platform(), "machine": platform.machine(),
        "python": platform.python_version(),
        "clang": subprocess.check_output(["clang", "--version"], text=True).splitlines()[0],
        "profile": args.profile, "rows": rows, "logical_bytes": rows * COLUMNS * 8,
        "verified": {n: output.decode().splitlines() for n, output in answers.items()},
        "invalid_cases": len(INVALID_INPUTS), "builds": {},
    }
    binaries = {}
    for label, root in roots.items():
        out = folder / label
        build = [sys.executable, args.compiler / "crank", "build", "engine/column/main.crk",
                 *FLAGS, "-o", out]
        source = revision(root)
        subprocess.run(build, cwd=root, check=True, stdout=sys.stderr, timeout=180)
        binary = binaries[label] = out / "program"
        for data in INVALID_INPUTS:
            verify([binary], data, None)
        for count, answer in answers.items():
            command = [binary]
            if count == rows:
                command = ["/usr/bin/time", "-f", "%M", "-o", out / "rss", binary]
            verify(command, f"{count}\n".encode(), answer)
        result["builds"][label] = {
            **source, "bytes": binary.stat().st_size,
            "sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
            "peak_rss_kib": int((out / "rss").read_text()),
        }

    if args.baseline:
        samples = []
        order = list(binaries)
        for _ in range(args.pairs):
            samples.append([{"build": key, "ns": verify([binaries[key]], f"{rows}\n".encode(),
                                                        answers[rows])} for key in order])
            order.reverse()
        result["paired_process_ns"] = samples
        result["scope"] = "startup, page allocation, generation, scan, filter and output"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", required=True, type=Path)
    parser.add_argument("--profile", choices=PROFILES, default="smoke")
    parser.add_argument("--baseline", type=Path, help="second CrankBase checkout for paired timing")
    parser.add_argument("--pairs", type=int, choices=(2, 6, 12), default=6)
    args = parser.parse_args()
    args.compiler = args.compiler.resolve()
    if args.profile == "full" and args.baseline:
        parser.error("full is a single scale check")
    with tempfile.TemporaryDirectory() as work:
        print(json.dumps(run(args, Path(work)), indent=2))


if __name__ == "__main__":
    main()
