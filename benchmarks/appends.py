# SPDX-License-Identifier: Apache-2.0
"""Isolate final-page padding, segment count and the cost of previous data."""

import argparse
import hashlib
import json
from pathlib import Path
import tempfile

from column import PAGE_BYTES, revision
from mvp import HEADER, ROOT, ROW, build, host, measure, snapshot
from oracle import COLUMNS, PERIOD, expected

MATRIX = {
    "tail": [(256, 1, n) for n in (1, 8, 64, 255, 256, 257)],
    "segments": [(4096, n, 1) for n in (1, 2, 4, 8, 16)],
    "history": [(n, 1, 1) for n in (256, 1024, 4096, 16384, 65536)],
}
SMOKE = {"tail": [(256, 1, n) for n in (1, 256, 257)], "segments": [(512, 2, 1)]}


def dimensions(rows, segments, added):
    if min(rows, segments, added) <= 0 or rows % segments or (rows // segments) % 256:
        raise ValueError("the prior segments must contain whole pages")
    pages = rows // 256 + (added + 255) // 256
    logical = (rows + added) * ROW.size
    return {
        "logical_bytes": logical, "pages": pages,
        "padding_bytes": pages * PAGE_BYTES - logical,
        "snapshot_bytes": 72 + 112 * (segments + 1) + pages * PAGE_BYTES,
        "prior_payload_bytes": rows * ROW.size,
    }


def row_period():
    data = bytearray(PERIOD * ROW.size)
    for r in range(PERIOD):
        ROW.pack_into(data, r * ROW.size, *((17 * r + 31 * c + 7) % PERIOD for c in range(COLUMNS)))
    return memoryview(data)


def load(work, store, data, batch, start, rows, label, samples):
    with tempfile.TemporaryFile(dir=work) as stream:
        stream.write(HEADER.pack(b"CBL1", COLUMNS, 0, rows, batch))
        left = rows
        while left:
            at = start % PERIOD
            count = min(PERIOD - at, left)
            stream.write(data[at * ROW.size:(at + count) * ROW.size])
            start += count
            left -= count
        stream.seek(0)
        measure(samples, label, [work / "loader/program"], store, work / "rss",
                f"{batch}\n".encode(), stdin=stream)


def fingerprint(store):
    result = {}
    for path in sorted(store.glob("s*")):
        stat = path.stat()
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        result[path.name] = (stat.st_ino, stat.st_mtime_ns, digest)
    return result


def verified_snapshot(store, lengths):
    count = len(lengths)
    result = snapshot(store, count)
    sizes = dict(result["files"])
    manifest_bytes = sizes.pop("MANIFEST")
    expected_sizes = [80 + ((n + 255) // 256) * PAGE_BYTES for n in lengths]
    if manifest_bytes != 72 + 32 * count or sorted(sizes.values()) != sorted(expected_sizes):
        raise ValueError("unexpected manifest or segment size")
    return result


def trial(work, store, data, rows, segments, added):
    shape = dimensions(rows, segments, added)
    stride = rows // segments
    samples = []
    for i in range(segments):
        load(work, store, data, i + 1, i * stride, stride, "prepare", samples)
    before = verified_snapshot(store, [stride] * segments)
    prior = fingerprint(store)
    if before["snapshot_bytes"] != 72 + 112 * segments + rows * ROW.size:
        raise ValueError("unexpected prior file sizes")
    for action in ("append", "retry"):
        load(work, store, data, segments + 1, rows, added, action, samples)
        current = verified_snapshot(store, [stride] * segments + [added])
        if current["snapshot_bytes"] != shape["snapshot_bytes"]:
            raise ValueError("physical costs disagree with the layout")
        files = fingerprint(store)
        if action == "append":
            if not prior.items() <= files.items():
                raise ValueError("append changed an earlier segment")
            committed = current, files, (store / "MANIFEST").stat().st_ino
        elif committed != (current, files, (store / "MANIFEST").stat().st_ino):
            raise ValueError("retry changed published bytes")
        measure(samples, "reopen_and_scan_after_" + action, [work / "reader/program"], store,
                work / "rss", expected(rows + added), input=b"\xff\xff")
    return {"prior_rows": rows, "prior_segments": segments, "append_rows": added,
            **shape, "net_growth_bytes": current["snapshot_bytes"] - before["snapshot_bytes"],
            "manifest_sha256": current["manifest_sha256"], "files": current["files"],
            "samples": samples}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", required=True, type=Path)
    parser.add_argument("--profile", choices=("smoke", "matrix"), default="smoke")
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    data = row_period()
    with tempfile.TemporaryDirectory() as workdir:
        work = Path(workdir)
        report = {"engine": revision(ROOT), "compiler": revision(compiler), "host": host(work),
                  "profile": args.profile, "columns": COLUMNS, "input_period_sha256": hashlib.sha256(data).hexdigest(),
                  "scope": "fresh processes, file verification warms cache before append and reopen",
                  "builds": {name: build(compiler, work, name, cap)
                             for name, cap in (("loader", "8MiB"), ("reader", "4MiB"))},
                  "cases": []}
        matrix = SMOKE if args.profile == "smoke" else MATRIX
        for run in range(1 if args.profile == "smoke" else 3):
            for axis, cases in matrix.items():
                for case in cases[run:] + cases[:run]:
                    with tempfile.TemporaryDirectory(dir=work) as directory:
                        result = trial(work, Path(directory), data, *case)
                        report["cases"].append({"axis": axis, "round": run + 1, **result})
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
