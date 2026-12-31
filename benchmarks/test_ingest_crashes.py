# SPDX-License-Identifier: Apache-2.0
"""Interrupt indexed ingestion around both the index and manifest renames."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_crashes import FIRST, NEXT, request
    from .test_selective import expected_sidecar, sidecar_path
    from .test_store import FULL, MANIFEST, expected, segment_path, write_manifest, write_segment
else:
    from test_crashes import FIRST, NEXT, request
    from test_selective import expected_sidecar, sidecar_path
    from test_store import FULL, MANIFEST, expected, segment_path, write_manifest, write_segment


@unittest.skipUnless(__name__ == "__main__", "needs fault-linked loader and both readers")
class IndexedIngestRecovery(unittest.TestCase):
    def load(self, root, batch, rows, fault=""):
        return subprocess.run(
            [loader], cwd=root, env={**os.environ, "CB_TEST_FAULT": fault},
            input=b"CBI1" + request(batch, rows)[4:], capture_output=True, timeout=30,
        )

    def accepted(self, run, generation):
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, f"{generation}\n".encode())

    def reopen(self, root, second=None):
        batches = [FIRST] if second is None else [FIRST, NEXT]
        ids = [1] if second is None else [1, second]
        with TemporaryDirectory() as directory:
            model = Path(directory)
            entries = []
            for batch, (rows, segment) in enumerate(zip(batches, ids, strict=True), 1):
                entry = write_segment(model, batch, segment, rows)
                entries.append(entry)
                self.assertEqual(segment_path(root, segment).read_bytes(),
                                 segment_path(model, segment).read_bytes())
                self.assertEqual(sidecar_path(root, segment).read_bytes(),
                                 expected_sidecar(model, entry, 2))
            write_manifest(model, 2, entries)
            self.assertEqual((root / MANIFEST).read_bytes(), (model / MANIFEST).read_bytes())
        for program, projection in ((reader, FULL), (selective, 1)):
            run = subprocess.run([program], cwd=root, input=struct.pack("<H", projection),
                                 capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, expected(batches, projection))

    def run_case(self, trace, index, mode):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.accepted(self.load(root, 1, FIRST), 1)
            run = self.load(root, 2, NEXT, f"{mode}{index + 1}")
            self.assertTrue(run.stderr.startswith(trace[:index + 1]), run.stderr)
            if mode == "S":
                self.accepted(run, 2)
                self.assertEqual(run.stderr, trace[:index] + b"W" + trace[index:])
            else:
                self.assertEqual(run.returncode, 1 if mode == "E" else -signal.SIGKILL, run.stderr)
                self.assertEqual(run.stdout, b"")
                if mode != "E":
                    # The child has been reaped. Only this fixture owns the lock.
                    (root / "WRITER").unlink(missing_ok=True)

            # The first rename alone cannot make the new batch visible.
            def visible(rename):
                return mode == "S" or index > rename or (index == rename and mode == "A")

            published = visible(trace.rindex(b"R"))
            self.assertEqual(sidecar_path(root, 2).exists(), visible(trace.index(b"R")))
            self.reopen(root, 2 if published else None)

            # An interrupted batch can leave an orphan. Exclusive creation
            # skips that segment name, whereas a committed retry keeps it.
            retry_id = 3 if not published and segment_path(root, 2).exists() else 2
            retry = self.load(root, 2, NEXT)
            self.accepted(retry, 2)
            if published:
                self.assertNotIn(b"W", retry.stderr)
                self.assertNotIn(b"R", retry.stderr)
            self.reopen(root, retry_id)

    def test_second_indexed_batch(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.accepted(self.load(root, 1, FIRST), 1)
            run = self.load(root, 2, NEXT)
            self.accepted(run, 2)
            self.reopen(root, 2)
            trace = run.stderr
        self.assertRegex(trace, rb"^D+W+FD*W+FRDD+W+FRDD+$")
        cases = [(i, mode) for i, op in enumerate(trace)
                 for mode in ("BAEST" if op == ord("W") else "BAE")]
        print(f"indexed generation=2 events={trace.decode()} cases={len(cases)}")
        for index, mode in cases:
            with self.subTest(call=index + 1, mode=mode):
                self.run_case(trace, index, mode)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("loader", type=Path)
    parser.add_argument("selective", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    loader, selective, reader = args.loader.resolve(), args.selective.resolve(), args.reader.resolve()
    native_main(argv=[__file__])
