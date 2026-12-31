# SPDX-License-Identifier: Apache-2.0
"""Isolated generated scan trials. The installed engine is never rewritten."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile

if __package__:
    from .column import FLAGS, ROOT, PROFILES, request, revision, verify
    from .oracle import COLUMNS, INVALID_INPUTS, expected
    from .timed import parse_output
else:
    from column import FLAGS, ROOT, PROFILES, request, revision, verify
    from oracle import COLUMNS, INVALID_INPUTS, expected
    from timed import parse_output

COLUMN = ROOT / "engine/column"
GENERATORS = ("reference", "mask", "wrapping")
WIDE = ("wide", "wrapping-wide")


def orders(names):
    for sequence in (names, names[::-1]):
        for i in range(len(sequence)):
            yield sequence[i:] + sequence[:i]


def replace_once(path, old, new):
    source = path.read_text()
    if source.count(old) != 1:
        raise ValueError(f"{path.name} no longer contains one {old!r}")
    path.write_text(source.replace(old, new))


def prepare(directory, variant):
    if variant not in GENERATORS + WIDE:
        raise ValueError("unknown scan variant")
    directory.mkdir()
    for path in COLUMN.glob("*.crk"):
        shutil.copyfile(path, directory / path.name)
    if variant == "mask":
        replace_once(directory / "generated.crk", "as u64 % 1024", "as u64 & 1023")
    if not variant.startswith("wrapping"):
        for entry in ("main.crk", "timed.crk"):
            replace_once(directory / entry, "import generated.{RunError, read_rows}\nimport masked.{generate}",
                         "import generated.{RunError, generate, read_rows}")
    else:
        shutil.copyfile(COLUMN / "trials/generator_test.crk", directory / "generator_test.crk")
    if variant in WIDE:
        shutil.copyfile(COLUMN / "trials/wide.crk", directory / "wide.crk")
        replace_once(directory / "query.crk", ", scan_page}", "}\nimport wide.{wide_scan_page}")
        replace_once(directory / "query.crk", "try scan_page(page, rows)", "try wide_scan_page(page, rows)")


def stages(binary, rows):
    output = subprocess.check_output([binary], input=request(rows), timeout=120)
    generation, scan, total = parse_output(output, rows)
    return {"generation_ns": generation, "scan_only_ns": scan, "total_ns": total}


def build(compiler, flags, work, name, archive):
    src = work / name
    prepare(src, name)
    crank = [sys.executable, compiler / "crank"]
    for module, variant in (("wide", "wide"), ("generator_test", "wrapping")):
        if name == variant:
            subprocess.run([*crank, "test", src / f"{module}.crk", "--backend", "native",
                            "--steps", "50000000"], check=True, stdout=sys.stderr, timeout=180)
    programs, metadata = {}, {}
    for entry in ("main", "timed"):
        out = src / entry
        subprocess.run([*crank, "build", src / f"{entry}.crk", *flags, "-o", out],
                       check=True, timeout=180, stdout=sys.stderr)
        binary = programs[entry] = out / "program"
        metadata[entry] = {"sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                           "bytes": binary.stat().st_size}
        with (archive / f"{name}-{entry}.asm").open("w") as stream:
            subprocess.run(["objdump", "-d", binary], stdout=stream, check=True)
    for count in (1, 3, 4, 5, 255, 256, 257, 65_535, 65_536, 65_537):
        verify([programs["main"]], request(count), expected(count))
        stages(programs["timed"], count)
    for data in INVALID_INPUTS:
        verify([programs["main"]], data, None)
    return programs, metadata


def trial(compiler, archive, wide):
    archive.mkdir()
    flags = FLAGS + (["--native-simd"] if wide else [])
    names = GENERATORS + (WIDE if wide else ())
    rows = PROFILES["chunk"]
    answer = expected(rows)
    programs, builds, rounds = {}, {}, []
    with tempfile.TemporaryDirectory() as work:
        for name in names:
            programs[name], builds[name] = build(compiler, flags, Path(work), name, archive)
        for order in orders(names):
            samples = []
            for name in order:
                pair = programs[name]
                elapsed = verify([pair["main"]], request(rows), answer)
                samples.append({"variant": name, "process_ns": elapsed, **stages(pair["timed"], rows)})
            rounds.append(samples)
    return {"compiler": revision(compiler), "flags": flags, "builds": builds,
            "rows": rows, "logical_bytes": rows * COLUMNS * 8, "rounds": rounds}


def report(data):
    names = tuple(data["builds"])
    if names not in (GENERATORS, GENERATORS + WIDE):
        raise ValueError("unexpected trial variants")
    actual = [tuple(s["variant"] for s in group) for group in data["rounds"]]
    if actual != list(orders(names)):
        raise ValueError("trial order is incomplete or unbalanced")
    lines = [f"### Crank `{data['compiler']['commit'][:12]}` · {len(actual)} rounds", "",
             "| Variant | Process ms | Generation ms | Scan ms | Scan GB/s | Process wins vs reference |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    samples = [{item["variant"]: item for item in group} for group in data["rounds"]]
    for name in names:
        process, generation, scan = (statistics.median(r[name][key] for r in samples)
                                     for key in ("process_ns", "generation_ns", "scan_only_ns"))
        wins = sum(r[name]["process_ns"] < r["reference"]["process_ns"] for r in samples)
        result = "—" if name == "reference" else f"{wins}/{len(samples)}"
        lines.append(f"| {name} | {process/1e6:.3f} | {generation/1e6:.3f} | {scan/1e6:.3f} | "
                     f"{data['logical_bytes']/scan:.3f} | {result} |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    args.directory.mkdir()
    evidence = {"engine": revision(ROOT), "cpu": next(line.split(":", 1)[1].strip()
                for line in Path("/proc/cpuinfo").read_text().splitlines() if line.startswith("model name")),
                "clang": subprocess.check_output(["clang", "--version"], text=True).splitlines()[0]}
    print("## Generated scan experiments · 65,537 rows\n")
    print("Compare within each compiler. Process medians use the original clock-free harness. "
          "Stage medians come from separate timed processes. Scan GB/s uses median scan time.")
    for key, compiler, wide in (("baseline", args.compiler, False), ("candidate", args.candidate, True)):
        evidence[key] = trial(compiler.resolve(), args.directory / key, wide)
        print("\n" + report(evidence[key]))
    (args.directory / "trials.json").write_text(json.dumps(evidence, indent=2) + "\n")


if __name__ == "__main__":
    main()
