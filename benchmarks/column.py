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

if __package__:
    from .oracle import COLUMNS, INVALID_INPUTS, SCALE_ROWS, VALID_ROWS, expected
else:
    from oracle import COLUMNS, INVALID_INPUTS, SCALE_ROWS, VALID_ROWS, expected

ROOT = Path(__file__).resolve().parents[1]
PROFILES = {"smoke": 257, "chunk": 65_537, "full": 100_000_000, "scale-sim": SCALE_ROWS}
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


def metrics(logical_bytes, elapsed_ns, rss_kib):
    if elapsed_ns <= 0 or rss_kib <= 0:
        raise ValueError("elapsed time and peak RSS must be positive")
    return {
        "elapsed_ns": elapsed_ns,
        "elapsed_ms": elapsed_ns / 1_000_000,
        "effective_mb_s": logical_bytes * 1_000 / elapsed_ns,
        "effective_gb_s": logical_bytes / elapsed_ns,
        "peak_rss_kib": rss_kib,
        "rss_below_5_mib": rss_kib < 5 * 1024,
    }


def request(rows):
    if rows == SCALE_ROWS:
        return b"scale-sim\n"
    return f"{rows}\n".encode()


def measure(binary, rows, answer, rss):
    elapsed = verify(["/usr/bin/time", "-f", "%M", "-o", rss, binary], request(rows), answer)
    return metrics(rows * COLUMNS * 8, elapsed, int(rss.read_text()))


PEER_ORDERS = (
    ("engine", "c", "rust"), ("c", "rust", "engine"), ("rust", "engine", "c"),
    ("rust", "c", "engine"), ("c", "engine", "rust"), ("engine", "rust", "c"),
)


def compare_peers(checkout, folder, engine, rows, answer, assembly=None):
    """Use unmodified CrankScope sources from a separately identified checkout."""
    sources = checkout / "benchmarks" / "crankdb"
    commands = {
        "c": ["clang", "-std=c11", "-O3", "-Wall", "-Wextra"],
        "rust": ["rustc", "--edition=2021", "-C", "opt-level=3", "-C", "overflow-checks=yes"],
    }
    programs = {"engine": engine}
    builds = {}
    for key, command in commands.items():
        src = sources / ("bench_wide_htap.c" if key == "c" else "bench_wide_htap.rs")
        binary = programs[key] = folder / key
        subprocess.run([*command, src, "-o", binary], check=True, timeout=180, stdout=sys.stderr)
        builds[key] = {
            "compiler": subprocess.check_output([command[0], "--version"], text=True).splitlines()[0],
            "flags": command[1:], "source_sha256": hashlib.sha256(src.read_bytes()).hexdigest(),
            "bytes": binary.stat().st_size, "sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        }
    if assembly is not None:
        assembly.mkdir()
        for name, binary in programs.items():
            with (assembly / f"{name}.asm").open("w") as stream:
                subprocess.run(["objdump", "-d", binary], stdout=stream, check=True)
    for binary in programs.values():
        for count in VALID_ROWS:
            if count <= rows:
                verify([binary], request(count), expected(count))
    # Use every ordering once, with each build first twice.
    rounds = []
    for order in PEER_ORDERS:
        rounds.append([{"build": key, **measure(programs[key], rows, answer, folder / "rss")}
                       for key in order])
    return {"source": revision(checkout), "builds": builds, "rounds": rounds,
            "scope": "equal generated workload and output, Crank heap limit applies only to engine"}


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
        "chunks": (rows + 65_535) // 65_536, "pages": (rows + 255) // 256,
        "page_bytes": PAGE_BYTES, "heap_limit_bytes": PAGE_BYTES,
        "scope": "whole native process including startup, allocation, generation, "
                 "predicate, scan, aggregation, output and GNU time wrapper",
        "clock": "perf_counter_ns", "engine_threads": 1,
        "dataset": "(17 * row + 31 * column + 7) % 1024",
        "cache": "uncontrolled, smaller boundary cases run first",
        "cpu": next((line.partition(":")[2].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                     if line.startswith("model name")), platform.processor()),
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
            if count != rows:
                verify([binary], request(count), answer)
        measured = measure(binary, rows, answers[rows], out / "rss")
        result["builds"][label] = {
            **source, "bytes": binary.stat().st_size,
            "sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
            **measured,
        }

    # Same source and flags with one byte less must reject a valid request.
    limited = folder / "below-page"
    subprocess.run([sys.executable, args.compiler / "crank", "build", "engine/column/main.crk",
                    *FLAGS[:-1], str(PAGE_BYTES - 1), "-o", limited], cwd=ROOT, check=True,
                   stdout=sys.stderr, timeout=180)
    verify([limited / "program"], request(1), None)
    result["heap_control"] = {"limit_bytes": PAGE_BYTES - 1, "rows": 1, "exit": 1,
                              "sha256": hashlib.sha256((limited / "program").read_bytes()).hexdigest()}

    if args.peers:
        result["peers"] = compare_peers(args.peers.resolve(), folder, binaries["engine"], rows,
                                         answers[rows], args.assembly)
    if args.baseline:
        samples = []
        order = list(binaries)
        for _ in range(args.pairs):
            samples.append([{"build": key, "ns": verify([binaries[key]], f"{rows}\n".encode(),
                                                        answers[rows])} for key in order])
            order.reverse()
        result["paired_process_ns"] = samples
        result["paired_scope"] = "whole native process without GNU time wrapper"
    if args.timed:
        if __package__:
            from .timed import measure as measure_stages
        else:
            from timed import measure as measure_stages
        result["timing"] = measure_stages(args.compiler, args.profile)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", required=True, type=Path)
    parser.add_argument("--profile", choices=(*PROFILES, "realistic", "realistic_sparse", "realistic-business"), default="smoke")
    parser.add_argument("--timed", action="store_true",
                        help="also measure generation and scan in a separate process")
    parser.add_argument("--peers", type=Path, help="CrankScope checkout containing C and Rust sources")
    parser.add_argument("--assembly", type=Path, help="save disassembly of all three peer binaries")
    parser.add_argument("--baseline", type=Path, help="second CrankBase checkout for paired timing")
    parser.add_argument("--pairs", type=int, choices=(2, 6, 12), default=6)
    args = parser.parse_args()
    args.compiler = args.compiler.resolve()
    if args.assembly and not args.peers:
        parser.error("--assembly requires --peers")
    if platform.system() != "Linux":
        parser.error("requires Linux and GNU time")
    if args.profile in ("realistic-business", "realistic_sparse"):
        if args.baseline or args.peers or args.timed:
            parser.error("mixed profiles have their own controls and timing boundaries")
        if args.profile == "realistic-business":
            import realistic_business as experiment
        else:
            import realistic_sparse as experiment
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work) / "mixed"
            entry = args.profile.replace("-", "_")
            engine, compiler = revision(ROOT), revision(args.compiler)
            if engine["dirty"] or compiler["dirty"]:
                parser.error("mixed receipts require clean engine and compiler checkouts")
            subprocess.run([sys.executable, args.compiler / "crank", "build",
                            f"engine/column/{entry}.crk", "--target", "native", "--release",
                            "--memory-limit", "1048576", "-o", folder], cwd=ROOT, check=True,
                           stdout=sys.stderr, timeout=180)
            data = experiment.collect(folder / "program", engine["commit"], compiler["commit"])
            print(json.dumps(data, indent=2, sort_keys=True))
        return
    if args.profile == "realistic":
        if args.baseline or args.peers or args.timed:
            parser.error("realistic has its own control and timing boundaries")
        import realistic
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            engine, compiler = revision(ROOT), revision(args.compiler)
            for entry in ("column/realistic", "column/realistic_packed", "column/realistic_compact", "hybrid/key_index"):
                subprocess.run([sys.executable, args.compiler / "crank", "build", f"engine/{entry}.crk",
                                "--target", "native", "--release", "--memory-limit", "1MiB",
                                "-o", folder / Path(entry).name], cwd=ROOT, check=True,
                               stdout=sys.stderr, timeout=180)
            data = realistic.collect(folder, engine["commit"], compiler["commit"])
            data["dirty"] = {"engine": engine["dirty"], "compiler": compiler["dirty"]}
            print(json.dumps(data, indent=2, sort_keys=True))
        return
    if args.profile in ("full", "scale-sim") and (args.baseline or args.peers):
        parser.error("scale profiles run once, without a baseline or peers")
    with tempfile.TemporaryDirectory() as work:
        print(json.dumps(run(args, Path(work)), indent=2))


if __name__ == "__main__":
    main()
