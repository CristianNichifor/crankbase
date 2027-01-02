# SPDX-License-Identifier: Apache-2.0
"""Pair strict and zone-pruned projections on identical reopened typed pages."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
import struct
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from column import ROOT, revision
import summary
from summary import require
from test_catalog import evolved, fnv64
from test_typed_projection import MAX, encode
from test_typed_publication import invoke
from test_typed_store import manifest, words

PAIRS = 4
MODES = ("sel", "zsl")
SIZES = (256,) * 8 + (65,)
# Unsigned predicate ID, inclusive bounds, output ID.
CASES = {
    "Labels across boundary": (1, 485, 553, 2),
    "Binary tail": (1, 2048, 2112, 3),
    "Nullable score": (4, 0, 0, 2),
    "All binary values": (1, 0, MAX, 3),
    "Outside all zones": (1, 5000, 5100, 2),
}


def digest(data):
    return sha256(data).hexdigest()


def zone(rows, field):
    values = [row[field - 1] for row in rows if row[field - 1] is not None]
    return min(values, default=0), max(values, default=0), len(rows) - len(values)


def fixture():
    groups = []
    labels = [None, b"", "Zürich".encode(), b"Oslo", b"Lisbon", b"Berlin"]
    for index, count in enumerate(SIZES):
        rows = []
        for offset in range(count):
            key = index * 256 + offset
            blob = b"\x00\xff" + key.to_bytes(4, "little") + b"x" * (key % 23)
            if offset == 0:
                blob = None
            elif offset == 1:
                blob = b""
            score = None if index == 3 or key % 7 == 0 else key % 32
            rows.append((key, labels[key % len(labels)], blob, score))
        groups.append(rows)

    payloads, pages = zip(*(encode(rows) for rows in groups), strict=True)
    # Independent CBTS0002 bytes bind the statistics to each page ordinal.
    body = b"CBTS0002" + manifest(pages)[8:48]
    for i, (page, rows) in enumerate(zip(pages, groups, strict=True)):
        entry = words(len(page), len(rows)) + page[-8:] + words(*zone(rows, 1), *zone(rows, 4))
        seal = 0xCBF29CE484222325 ^ i
        for byte in entry:
            seal = ((seal ^ byte) * 0x100000001B3) & MAX
        body += entry + words(seal)
    files = {"CATALOG": evolved(), "PAGES": body + words(fnv64(body))}
    files.update({f"PAGE.{i}": page for i, page in enumerate(pages)})
    return groups, payloads, files


def oracle(groups, files, case, mode):
    field, low, high, column = CASES[case]
    read = skipped = scanned = avoided = matched = ordinal = 0
    records = bytearray()
    for i, rows in enumerate(groups):
        size = len(files[f"PAGE.{i}"])
        smallest, largest, nulls = zone(rows, field)
        if mode == "zsl" and (nulls == len(rows) or smallest > high or largest < low):
            skipped += 1
            avoided += size
        else:
            read += 1
            scanned += size
        # The row oracle evaluates every tuple independently of predicted skips.
        for row in rows:
            key = row[field - 1]
            if key is not None and low <= key <= high:
                value = row[column - 1]
                records += words(ordinal, MAX) if value is None else words(ordinal, len(value)) + value
                matched += 1
            ordinal += 1
    return words(matched, read, skipped, scanned, avoided) + records


def counters(reply):
    matched, read, skipped, scanned, avoided = struct.unpack_from("<5Q", reply)
    return dict(matched=matched, pages_read=read, pages_skipped=skipped, scan_bytes=scanned,
                skipped_bytes=avoided, output_bytes=len(reply), value_bytes=len(reply) - 40 - 16 * matched,
                records_sha256=digest(reply[40:]))


def order(index):
    return MODES if index % 2 == 0 else MODES[::-1]


def execute(program, root, case, mode, expected, timed):
    query = words(*CASES[case])
    if timed:
        start = perf_counter_ns()
    run = invoke(program, root, mode.encode("ascii"), query)
    elapsed = perf_counter_ns() - start if timed else 0
    require(run.returncode == 0 and run.stdout == expected,
            f"{mode} on {case} disagrees with row or page model, status {run.returncode}")
    return dict(mode=mode, elapsed_ns=elapsed, **counters(run.stdout))


def check_snapshot(root, files):
    for name, body in files.items():
        require((root / name).read_bytes() == body, f"unexpected persisted bytes in {name}")


def exercise(compiler, build, root, timed):
    groups, payloads, files = fixture()
    program = build / "typed_store/program"
    (root / "CATALOG").write_bytes(evolved())
    for i, payload in enumerate(payloads):
        run = invoke(program, root, b"zwrite", words(i) + payload)
        require(run.returncode == 0 and not run.stdout, f"page {i} publication failed")
    check_snapshot(root, files)
    trials = {}
    for case in CASES:
        expected = {mode: oracle(groups, files, case, mode) for mode in MODES}
        for mode in MODES:
            execute(program, root, case, mode, expected[mode], False)
        if timed:
            trials[case] = [[execute(program, root, case, mode, expected[mode], True)
                             for mode in order(i)] for i in range(PAIRS)]
    check_snapshot(root, files)
    if timed:
        return dict(schema=1, engine=revision(ROOT), compiler=revision(compiler),
                    program_sha256=digest(program.read_bytes()), trials=trials,
                    files={name: digest(body) for name, body in files.items()})


def render(data):
    groups, _, files = fixture()
    require(summary.integer(data["schema"], "schema") == 1 and
            data["files"] == {k: digest(v) for k, v in files.items()},
            "wrong projection snapshot")
    require(set(data["trials"]) == set(CASES), "missing or extra projection case")
    summary.sha256(data["program_sha256"], "typed_store")
    lines = ["### Reopened typed projections with and without zone pruning", "",
             f"{sum(SIZES):,} rows · 4 columns · {len(SIZES)} pages · {PAIRS} alternating pairs. "
             "All ordinals, values, NULLs and page counts matched the oracle.", "",
             "| Projection | Hits | Pages read | Scan B | Value B | Reply B | Median ms |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for case in CASES:
        pairs = data["trials"][case]
        require(len(pairs) == PAIRS, "wrong projection pair count")
        expected = {mode: counters(oracle(groups, files, case, mode)) for mode in MODES}
        samples = {mode: [] for mode in MODES}
        for i, pair in enumerate(pairs):
            require(tuple(item["mode"] for item in pair) == order(i), "wrong projection order")
            for item in pair:
                mode = item["mode"]
                elapsed = summary.integer(item["elapsed_ns"], "elapsed_ns", 1)
                for key, value in expected[mode].items():
                    require(type(item[key]) is type(value) and item[key] == value,
                            f"{case} {mode} invalid {key}")
                samples[mode].append(elapsed / 1e6)
        strict, pruned = (expected[m] for m in MODES)
        first, second = (median(samples[m]) for m in MODES)
        lines.append(f"| {case} | {strict['matched']:,} | {strict['pages_read']} / {pruned['pages_read']} "
                     f"| {strict['scan_bytes']:,} / {pruned['scan_bytes']:,} | {strict['value_bytes']:,} "
                     f"| {strict['output_bytes']:,} | {first:.3f} / {second:.3f} |")
    lines.extend(["", "Pairs show strict / pruned. Scan bytes count encoded page files, excluding the "
                  "catalog and manifest. Reply bytes include framing. After untimed checks each trial "
                  "includes launch, file reads, validation and stdout. Physical disk traffic is unknown."])
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    parser.add_argument("output", type=Path, nargs="?")
    args = parser.parse_args()
    with TemporaryDirectory() as work:
        result = exercise(args.compiler.resolve(), args.build.resolve(), Path(work), args.output is not None)
    if args.output is not None:
        text = render(result)
        args.output.write_text(json.dumps(result, indent=2) + "\n")
        print(text)
