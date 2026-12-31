# SPDX-License-Identifier: Apache-2.0
"""Interrupt the second indexed append after one durable session reply."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from . import test_ingest_crashes as ingest
else:
    import test_ingest_crashes as ingest

FIRST = b"CBI1" + ingest.request(1, ingest.FIRST)[4:]
SECOND = b"CBI1" + ingest.request(2, ingest.NEXT)[4:]
ACK1 = struct.pack("<Q", 1)
ACK2 = struct.pack("<Q", 2)


@unittest.skipUnless(__name__ == "__main__", "needs fault-linked Column session and both readers")
class ColumnSessionRecovery(unittest.TestCase):
    # Compare both readers and every published file against the same
    # independent model as the one-shot indexed loader.
    reopen = ingest.IndexedIngestRecovery.reopen

    def write(self, root, data, fault=""):
        return subprocess.run(
            [session], cwd=root, env={**os.environ, "CB_TEST_FAULT": fault},
            input=data, capture_output=True, timeout=30,
        )

    def run_case(self, first, second, index, mode):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            run = self.write(root, FIRST + SECOND, f"{mode}{len(first) + index + 1}")
            prefix = first + second[:index + 1]
            self.assertTrue(run.stderr.startswith(prefix), run.stderr)
            if mode == "S":
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, ACK1 + ACK2)
                self.assertEqual(run.stderr, prefix + second[index:])
            else:
                self.assertEqual(run.returncode, 1 if mode == "E" else -signal.SIGKILL, run.stderr)
                self.assertEqual(run.stdout, ACK1)
                if mode != "E":
                    # The child has been reaped. This fixture owns the store.
                    (root / "WRITER").unlink(missing_ok=True)

            def visible(rename):
                return mode == "S" or index > rename or (index == rename and mode == "A")

            published = visible(second.rindex(b"R"))
            self.assertEqual(ingest.sidecar_path(root, 2).exists(), visible(second.index(b"R")))
            self.reopen(root, 2 if published else None)

            # The next free segment ID skips any orphan from the interruption.
            retry_id = 3 if not published and ingest.segment_path(root, 2).exists() else 2
            retry = self.write(root, SECOND)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(retry.stdout, ACK2)
            if published:
                self.assertNotIn(b"W", retry.stderr)
                self.assertNotIn(b"R", retry.stderr)
            self.reopen(root, retry_id)

    def test_second_append(self):
        with TemporaryDirectory() as directory:
            run = self.write(directory, FIRST)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, ACK1)
            first = run.stderr
        with TemporaryDirectory() as directory:
            run = self.write(directory, FIRST + SECOND)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, ACK1 + ACK2)
            self.assertTrue(run.stderr.startswith(first), run.stderr)
            second = run.stderr[len(first):]
        self.assertRegex(first, rb"^D+W+FD*W+FRDD+W+FRDD+$")
        self.assertRegex(second, rb"^W+FD*W+FRDD+W+FRDD+$")
        cases = [(i, mode) for i, op in enumerate(second)
                 for mode in ("BAEST" if op == ord("W") else "BAE")]
        print(f"column session events={second.decode()} cases={len(cases)}")
        for index, mode in cases:
            with self.subTest(call=index + 1, mode=mode):
                self.run_case(first, second, index, mode)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("selective", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    session = args.session.resolve()
    ingest.selective = args.selective.resolve()
    ingest.reader = args.reader.resolve()
    native_main(argv=[__file__])
