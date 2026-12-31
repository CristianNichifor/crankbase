# SPDX-License-Identifier: Apache-2.0
"""Sweep atomic sidecar publication faults across two indexed segments."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_query import FULL
    from .test_selective import expected_sidecar, sidecar_path
    from .test_store import expected, write_manifest, write_segment
else:
    from test_query import FULL
    from test_selective import expected_sidecar, sidecar_path
    from test_store import expected, write_manifest, write_segment

BATCHES = [
    [(0, 7), (255, 13), (256, 91)],
    [(1, 21), (2, 34), (257, 55), (3, 89)],
]
TRACE = b"WFRDDWFRDD"


@unittest.skipUnless(__name__ == "__main__", "needs wrapped indexer and both readers")
class IndexCrashRecovery(unittest.TestCase):
    def prepare(self, root):
        descriptors = [
            write_segment(root, 10 + i, 20 + i, rows)
            for i, rows in enumerate(BATCHES)
        ]
        write_manifest(root, 2, descriptors)
        return descriptors

    def run_indexer(self, root, fault=""):
        return subprocess.run(
            [str(indexer)], cwd=root, env={**os.environ, "CB_TEST_FAULT": fault},
            capture_output=True, timeout=30,
        )

    def read(self, root, executable, projection, result=None):
        run = subprocess.run(
            [str(executable)], cwd=root, input=struct.pack("<H", projection),
            capture_output=True, timeout=30,
        )
        self.assertEqual(run.returncode, 1 if result is None else 0, run.stderr[:240])
        self.assertEqual(run.stdout, result or b"")
        return run

    def run_case(self, index, mode):
        with TemporaryDirectory(prefix="cb-index-crash-") as directory:
            root = Path(directory)
            descriptors = self.prepare(root)
            run = self.run_indexer(root, f"{mode}{index + 1}")
            self.assertTrue(run.stderr.startswith(TRACE[:index + 1]), run.stderr)

            if mode == "S":
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, b"2\n")
                self.assertEqual(run.stderr, TRACE[:index] + b"W" + TRACE[index:])
            elif mode in ("B", "A", "T"):
                self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
                self.assertEqual(run.stderr, TRACE[:index + 1])
                self.assertEqual(run.stdout, b"")
            else:
                self.assertEqual(mode, "E")
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertEqual(run.stderr, TRACE[:index + 1])
                self.assertEqual(run.stdout, b"")

            renames = [position for position, event in enumerate(TRACE) if event == ord("R")]
            published = sum(
                mode == "S" or index > rename or (index == rename and mode == "A")
                for rename in renames
            )
            expected_result = expected(BATCHES, FULL)
            # The strict reader must continue to validate the source snapshot,
            # regardless of how many sidecars reached their final names.
            self.read(root, strict_reader, FULL, expected_result)

            for position, descriptor in enumerate(descriptors):
                path = sidecar_path(root, descriptor[1])
                if position < published:
                    self.assertEqual(path.read_bytes(), expected_sidecar(root, descriptor, 2))
                else:
                    self.assertFalse(path.exists(), path.name)

            if published == len(descriptors):
                self.read(root, selective, 1, expected(BATCHES, 1))
            else:
                self.read(root, selective, 1)

            # Re-running the indexer must finish every absent sidecar, while
            # preserving already-published files byte-for-byte.
            before = {
                sidecar_path(root, descriptor[1]):
                sidecar_path(root, descriptor[1]).read_bytes()
                for descriptor in descriptors
                if sidecar_path(root, descriptor[1]).exists()
            }
            retry = self.run_indexer(root)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(retry.stdout, b"2\n")
            self.assertEqual(retry.stderr, TRACE)
            for descriptor in descriptors:
                path = sidecar_path(root, descriptor[1])
                self.assertEqual(path.read_bytes(), expected_sidecar(root, descriptor, 2))
                if path in before:
                    self.assertEqual(path.read_bytes(), before[path])
            self.read(root, strict_reader, FULL, expected_result)
            self.read(root, selective, 1, expected(BATCHES, 1))

    def test_two_segment_sidecar_publication(self):
        # Verify the successful event sequence before injecting any cutoffs.
        with TemporaryDirectory(prefix="cb-index-trace-") as directory:
            root = Path(directory)
            self.prepare(root)
            success = self.run_indexer(root)
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertEqual(success.stdout, b"2\n")
            self.assertEqual(success.stderr, TRACE)

        cases = []
        for index, operation in enumerate(TRACE):
            modes = "BAEST" if operation == ord("W") else "BAE"
            cases.extend((index, mode) for mode in modes)
        print(f"index events={TRACE.decode()} segments=2 cases={len(cases)}")
        for index, mode in cases:
            with self.subTest(call=index + 1, event=chr(TRACE[index]), mode=mode):
                self.run_case(index, mode)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("indexer", type=Path)
    parser.add_argument("selective", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    indexer, selective, strict_reader = (path.resolve() for path in
                                         (args.indexer, args.selective, args.reader))
    native_main(argv=[__file__])
