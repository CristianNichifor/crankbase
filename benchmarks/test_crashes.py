# SPDX-License-Identifier: Apache-2.0
"""Sweep a test-only Linux loader across publication cutoffs in fresh stores.

SIGKILL exercises process recovery on the live filesystem. It does not erase
the kernel page cache or simulate a device losing unsynced writes.
"""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_store import ALL, FULL, expected
else:
    from test_store import ALL, FULL, expected

FIRST = [(1, 42), (257, 99)]
NEXT = [(i % 512, 3 * i + 1) for i in range(257)]


def request(batch, rows):
    return struct.pack("<4sHHIQ", b"CBL1", 2, 0, len(rows), batch) + b"".join(
        struct.pack("<QQ", *row) for row in rows
    )


@unittest.skipUnless(__name__ == "__main__", "needs test-linked loader and native reader")
class CrashRecovery(unittest.TestCase):
    def load(self, root, batch, rows, fault=""):
        return subprocess.run(
            [loader], cwd=root, env={**os.environ, "CB_TEST_FAULT": fault},
            input=request(batch, rows), capture_output=True, timeout=30,
        )

    def accepted(self, run, generation):
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, f"{generation}\n".encode())

    def reopen(self, root, batches):
        for _ in range(2):
            run = subprocess.run([reader], cwd=root, input=ALL, capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0 if batches else 1, run.stderr)
            self.assertEqual(run.stdout, expected(batches, FULL) if batches else b"")

    def run_case(self, prior, trace, index, mode):
        generation = len(prior) + 1
        with TemporaryDirectory() as directory:
            root = Path(directory)
            if prior:
                self.accepted(self.load(root, 1, FIRST), 1)
            run = self.load(root, generation, NEXT, f"{mode}{index + 1}")
            self.assertTrue(run.stderr.startswith(trace[:index + 1]), run.stderr)
            if mode == "S":
                # A short write must be retried by the runtime.
                self.accepted(run, generation)
                self.assertEqual(run.stderr, trace[:index] + b"W" + trace[index:])
            elif mode == "E":
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertEqual(run.stdout, b"")
            else:
                self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
                self.assertEqual(run.stdout, b"")
                # The child has been reaped. This fixture owns the whole store.
                (root / "WRITER").unlink(missing_ok=True)

            # A failed directory sync after rename leaves a visible manifest.
            # Verify its exact contents before retrying an unacknowledged ID.
            rename = trace.index(b"R")
            published = mode == "S" or index > rename or (index == rename and mode == "A")
            self.reopen(root, prior + [NEXT] if published else prior)
            self.accepted(self.load(root, generation, NEXT), generation)
            self.reopen(root, prior + [NEXT])

    def test_publication_boundaries(self):
        for prior in ([FIRST], []) if not smoke else ([FIRST],):
            with TemporaryDirectory() as directory:
                if prior:
                    self.accepted(self.load(directory, 1, FIRST), 1)
                run = self.load(directory, len(prior) + 1, NEXT)
                self.accepted(run, len(prior) + 1)
                self.reopen(directory, prior + [NEXT])
                trace = run.stderr
            # Segment writes, file sync, directory sync, temporary manifest
            # writes, file sync, rename, internal and explicit directory syncs.
            self.assertRegex(trace, rb"^D*W+FD+W+FRDD+$")
            if smoke:
                cases = [(trace.index(b"R"), "A"), (trace.index(b"W"), "T"),
                         (trace.rindex(b"W"), "S"), (len(trace) - 1, "E")]
            else:
                cases = [(i, mode) for i, op in enumerate(trace)
                         for mode in ("BAEST" if op == ord("W") else "BAE")]
            print(f"generation={len(prior) + 1} events={trace.decode()} cases={len(cases)}")
            for index, mode in cases:
                with self.subTest(generation=len(prior) + 1, call=index + 1, mode=mode):
                    self.run_case(prior, trace, index, mode)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("loader", type=Path)
    parser.add_argument("reader", type=Path)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    loader, reader, smoke = args.loader.resolve(), args.reader.resolve(), args.smoke
    native_main(argv=[__file__])
