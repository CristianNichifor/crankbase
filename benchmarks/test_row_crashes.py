# SPDX-License-Identifier: Apache-2.0
"""Sweep wrapped row-writer publication faults and check durable replay."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_row import expected_output, frame
else:
    from test_row import expected_output, frame

FIRST = [(1, 42, False), (257, 99, False)]
NEXT = [(1, 100, False), (3, 7, False)]


def query(key, snapshot):
    return struct.pack("<QQ", key, snapshot)


@unittest.skipUnless(__name__ == "__main__", "needs wrapped row writer and reader")
class RowCrashRecovery(unittest.TestCase):
    def write(self, root, encoded, fault=""):
        return subprocess.run(
            [str(writer)], cwd=root, env={**os.environ, "CB_TEST_FAULT": fault},
            input=encoded, capture_output=True, timeout=30,
        )

    def accepted(self, run, sequence):
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, f"{sequence}\n".encode())

    def replay(self, root, batches):
        # None means the first manifest rename has not happened yet. An empty
        # list means the initialized, empty manifest is visible.
        sequence = len(batches or [])
        for _ in range(2):
            run = subprocess.run(
                [str(reader)], cwd=root, input=query(1, sequence),
                capture_output=True, timeout=30,
            )
            self.assertEqual(run.returncode, 1 if batches is None else 0, run.stderr)
            if batches is None:
                self.assertEqual(run.stdout, b"")
            else:
                self.assertEqual(run.stdout, expected_output(batches, 1, sequence))

    def initialize(self, root):
        self.accepted(self.write(root, frame(1, 1, FIRST)), 1)

    def run_initial_fault_case(self, trace, index, mode):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            run = self.write(root, frame(1, 1, FIRST), f"{mode}{index + 1}")
            self.assertTrue(run.stderr.startswith(trace[:index + 1]), run.stderr)

            if mode == "S":
                self.accepted(run, 1)
                self.assertEqual(run.stderr, trace[:index] + b"W" + trace[index:])
            elif mode in ("B", "A", "T"):
                self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
                self.assertEqual(run.stdout, b"")
            else:
                self.assertEqual(mode, "E")
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertEqual(run.stdout, b"")

            renames = [i for i, operation in enumerate(trace) if operation == ord("R")]
            self.assertEqual(len(renames), 2)
            empty_rename, data_rename = renames
            if mode == "S" or index > data_rename or (index == data_rename and mode == "A"):
                visible = [FIRST]
            elif index > empty_rename or (index == empty_rename and mode == "A"):
                visible = []
            else:
                visible = None

            (root / "ROW.WRITER").unlink(missing_ok=True)
            self.replay(root, visible)

            # A missing or empty manifest makes this a new commit. If the
            # final rename already happened, this is an acknowledged retry.
            self.accepted(self.write(root, frame(1, 1, FIRST)), 1)
            self.replay(root, [FIRST])

    def run_fault_case(self, trace, index, mode):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.initialize(root)
            run = self.write(root, frame(2, 2, NEXT), f"{mode}{index + 1}")
            self.assertTrue(run.stderr.startswith(trace[:index + 1]), run.stderr)

            if mode == "S":
                # A successful short write must be retried by the runtime.
                self.accepted(run, 2)
                self.assertEqual(run.stderr, trace[:index] + b"W" + trace[index:])
            elif mode in ("B", "A", "T"):
                self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
                self.assertEqual(run.stdout, b"")
            else:
                self.assertEqual(mode, "E")
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertEqual(run.stdout, b"")

            # Rename publishes the new manifest. Earlier failures leave the
            # previous manifest authoritative, even if ROW.WAL has a suffix.
            rename = trace.index(b"R")
            published = mode == "S" or index > rename or (index == rename and mode == "A")
            committed = [FIRST, NEXT] if published else [FIRST]
            # A killed writer can leave the ownership marker behind. The test
            # owns this temporary store and clears it before opening a reader.
            (root / "ROW.WRITER").unlink(missing_ok=True)
            self.replay(root, committed)

            # Retry the exact second frame. It either publishes sequence 2 or
            # is recognized as an idempotent retry of the already published batch.
            self.accepted(self.write(root, frame(2, 2, NEXT)), 2)
            self.replay(root, [FIRST, NEXT])

    def test_publication_faults(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            initial = self.write(root, frame(1, 1, FIRST))
            self.accepted(initial, 1)
            first_trace = initial.stderr
        self.assertEqual(first_trace, b"DFDWFRDDWFWFRDD")
        first_cases = []
        for index, operation in enumerate(first_trace):
            modes = "BAEST" if operation == ord("W") else "BAE"
            first_cases.extend((index, mode) for mode in modes)
        print(f"row first events={first_trace.decode()} cases={len(first_cases)}")
        for index, mode in first_cases:
            with self.subTest(generation=1, call=index + 1,
                              event=chr(first_trace[index]), mode=mode):
                self.run_initial_fault_case(first_trace, index, mode)

        # Learn the successful operation trace from an actual second commit.
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.initialize(root)
            successful = self.write(root, frame(2, 2, NEXT))
            self.accepted(successful, 2)
            trace = successful.stderr

        self.assertEqual(trace, b"DWFWFRDD")

        cases = []
        for index, operation in enumerate(trace):
            modes = "BAEST" if operation == ord("W") else "BAE"
            cases.extend((index, mode) for mode in modes)
        print(f"row second events={trace.decode()} cases={len(cases)}")
        for index, mode in cases:
            with self.subTest(call=index + 1, event=chr(trace[index]), mode=mode):
                self.run_fault_case(trace, index, mode)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    writer, reader = args.writer.resolve(), args.reader.resolve()
    native_main(argv=[__file__])
