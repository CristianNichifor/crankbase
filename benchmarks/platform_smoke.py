# SPDX-License-Identifier: Apache-2.0
"""Portable native smoke checks for generated column scans and in-memory Row replay."""

import argparse
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

from column import revision
from oracle import expected
from test_row import expected_output, frame, request, word

ROOT = Path(__file__).resolve().parents[1]
ROWS = (1, 255, 256, 257)


def executable(output):
    return output / ("program.exe" if platform.system() == "Windows" else "program")


def build(compiler, source, output, *flags):
    subprocess.run([sys.executable, str(compiler / "crank"), "build", str(source),
                    "--target", "native", "--release", *flags, "-o", str(output)],
                   cwd=ROOT, check=True, stdout=sys.stderr, timeout=300)
    binary = executable(output)
    if not binary.is_file():
        raise ValueError(f"native executable was not produced: {binary}")
    return binary


def run(binary, data, status, expected_output, *, cwd=None):
    result = subprocess.run([str(binary)], input=data, cwd=cwd, capture_output=True, timeout=60)
    stdout = result.stdout
    if result.returncode != status or stdout != expected_output:
        raise ValueError(f"{binary.name}: status {result.returncode}, expected {status}; "
                         f"stdout {stdout[:200]!r}, expected {expected_output!r}; "
                         f"stderr {result.stderr[:200]!r}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True, help="Crank checkout directory")
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    with tempfile.TemporaryDirectory(prefix="cb-platform-smoke-") as temporary:
        work = Path(temporary)
        column = build(compiler, ROOT / "engine/column/main.crk", work / "column",
                       "--scalar", "--memory-limit", "3072000")
        row = build(compiler, ROOT / "engine/row/main.crk", work / "row")
        for count in ROWS:
            run(column, f"{count}\n".encode(), 0, expected(count))
        run(column, b"0\n", 1, b"")

        batches = [[(7, 0x1A0D0A, False), (9, 33, False)], [(7, 0, True)]]
        frames = [frame(2, 1, batches[0]), frame(7, 2, batches[1])]
        run(row, request(frames, 7, 1), 0, expected_output(batches, 7, 1))
        run(row, request(frames, 7, 2), 0, expected_output(batches, 7, 2))
        damaged = frame(7, 2, batches[1], checksum_delta=1)
        run(row, request([frames[0], damaged], 7, 2), 1, b"")

        writer = build(compiler, ROOT / "engine/row/writer.crk", work / "writer",
                       "--memory-limit", "1MiB")
        store = work / "store"
        store.mkdir()
        if platform.system() == "Windows":
            # The pinned Windows runtime cannot sync a directory.
            run(writer, frames[0], 1, b"", cwd=store)
            if list(store.iterdir()):
                raise ValueError("failed Windows write left store files")
            storage = "refused before publication"
        else:
            reader = build(compiler, ROOT / "engine/row/reader.crk", work / "reader",
                           "--memory-limit", "1MiB")
            for seq, payload in enumerate(frames, 1):
                run(writer, payload, 0, f"{seq}\n".encode(), cwd=store)
            run(writer, frames[0], 0, b"2\n", cwd=store)
            for seq in (1, 2):
                run(reader, word(7) + word(seq), 0, expected_output(batches, 7, seq), cwd=store)
            if (store / "ROW.WAL").read_bytes() != b"".join(frames):
                raise ValueError("retry changed the log")
            storage = "append, retry and reopen verified"

    report = {
        "ok": True,
        "compiler": revision(compiler),
        "engine": revision(ROOT),
        "host": {"system": platform.system(), "release": platform.release(),
                 "machine": platform.machine(), "python": platform.python_version()},
        "checks": {"storage": storage, "column_rows": list(ROWS), "column_invalid": True,
                   "row_history": True, "row_tombstone": True, "row_rejected_corrupt": True},
    }
    print(json.dumps(report, separators=(",", ":")))


if __name__ == "__main__":
    main()
