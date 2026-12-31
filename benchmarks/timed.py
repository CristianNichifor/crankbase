# SPDX-License-Identifier: Apache-2.0
"""Build and measure the instrumented generated-column scan kernel."""

import hashlib
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import time

if __package__:
    from .column import FLAGS, PROFILES, request, revision
    from .oracle import COLUMNS, expected
else:
    from column import FLAGS, PROFILES, request, revision
    from oracle import COLUMNS, expected

ROOT = Path(__file__).resolve().parents[1]


def parse_output(output, rows):
    output = output.replace(b"\r\n", b"\n")
    if not output.endswith(b"\n"):
        raise ValueError("timed output must end with a newline")
    lines = output.splitlines()
    canonical = expected(rows).splitlines()
    if lines[:len(canonical)] != canonical or len(lines) != len(canonical) + 3:
        raise ValueError("timed output does not contain the canonical scan and three timings")
    timings = []
    for line in lines[len(canonical):]:
        if not line or any(byte < 48 or byte > 57 for byte in line):
            raise ValueError("timings must be unsigned decimal integers")
        timings.append(int(line))
    generation_ns, scan_only_ns, total_ns = timings
    if min(timings) <= 0 or generation_ns + scan_only_ns > total_ns:
        raise ValueError("generation and scan timings must fit inside the total loop")
    return generation_ns, scan_only_ns, total_ns


def measure(compiler, profile):
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile}")
    compiler = Path(compiler).resolve()
    rows = PROFILES[profile]
    with tempfile.TemporaryDirectory(prefix="cb-timed-") as temporary:
        work = Path(temporary)
        out = work / "build"
        command = [sys.executable, str(compiler / "crank"), "build",
                   str(ROOT / "engine/column/timed.crk"), *FLAGS, "-o", str(out)]
        build_start = time.perf_counter_ns()
        subprocess.run(command, cwd=ROOT, check=True, stdout=sys.stderr, timeout=300)
        build_ns = time.perf_counter_ns() - build_start
        binary = out / "program"
        if not binary.is_file():
            raise ValueError(f"native timed binary was not produced: {binary}")
        start = time.perf_counter_ns()
        result = subprocess.run([str(binary)], input=request(rows), capture_output=True,
                                cwd=work, check=False, timeout=1800)
        process_wall_ns = time.perf_counter_ns() - start
        if result.returncode != 0:
            raise ValueError(f"timed kernel exited {result.returncode}: {result.stderr[:240]!r}")
        generation_ns, scan_only_ns, total_ns = parse_output(result.stdout, rows)
        logical_bytes = rows * COLUMNS * 8
        return {
            "profile": profile, "rows": rows, "logical_bytes": logical_bytes,
            "compiler": revision(compiler), "engine": revision(ROOT),
            "flags": list(FLAGS), "build_ns": build_ns,
            "binary_bytes": binary.stat().st_size,
            "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
            "generation_ns": generation_ns, "scan_only_ns": scan_only_ns,
            "total_ns": total_ns, "process_wall_ns": process_wall_ns,
            "scan_only_gb_s": logical_bytes / scan_only_ns,
        }


def render(timing, logical_bytes):
    if not isinstance(timing, dict):
        raise ValueError("timing evidence must be an object")
    if type(logical_bytes) is not int or logical_bytes <= 0:
        raise ValueError("logical_bytes must be a positive integer")
    if timing.get("logical_bytes") != logical_bytes:
        raise ValueError("timing logical_bytes does not match the scan")
    generation_ns, scan_only_ns, total_ns = (
        timing.get("generation_ns"), timing.get("scan_only_ns"), timing.get("total_ns")
    )
    process_wall_ns = timing.get("process_wall_ns")
    values = (generation_ns, scan_only_ns, total_ns, process_wall_ns)
    if any(type(value) is not int or value <= 0 for value in values):
        raise ValueError("timing fields must be positive integers")
    if generation_ns + scan_only_ns > total_ns or total_ns > process_wall_ns:
        raise ValueError("loop timings must fit within the measured process wall time")
    rate = logical_bytes / scan_only_ns
    supplied_rate = timing.get("scan_only_gb_s")
    if (type(supplied_rate) not in (int, float) or not math.isfinite(supplied_rate) or
            not math.isclose(supplied_rate, rate, rel_tol=1e-9, abs_tol=1e-12)):
        raise ValueError("scan_only_gb_s does not match logical bytes and scan time")
    return ("| Generation (ms) | Scan only (ms) | Total loop (ms) | "
            "Scan only (GB/s) | Instrumented process wall (ms) |\n"
            "| ---: | ---: | ---: | ---: | ---: |\n"
            f"| {generation_ns / 1_000_000:.3f} | {scan_only_ns / 1_000_000:.3f} | "
            f"{total_ns / 1_000_000:.3f} | {rate:.3f} | "
            f"{process_wall_ns / 1_000_000:.3f} |\n")
