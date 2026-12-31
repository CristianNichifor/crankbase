# SPDX-License-Identifier: Apache-2.0
"""Interrupt two wide Hybrid WAL appends and replay each committed prefix."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_loader import HEADER, request
    from .test_store import checksum
else:
    from test_loader import HEADER, request
    from test_store import checksum


WIDTH = 1500
ROWS = (tuple(range(WIDTH)), tuple(reversed(range(WIDTH))), (2**64 - 1,) * WIDTH)
BATCHES = (b"CBH1" + request(7, ROWS[:1])[4:], b"CBH1" + request(23, ROWS[1:])[4:])
TRACE = (b"DFDWFRDDWFWFRDD", b"DWFWFRDD")


def manifest(count):
    wal = b"".join(BATCHES[:count])
    prefix = struct.pack("<7Q", 0x314D4843, 1, len(wal), WIDTH, (0, 1, 3)[count],
                         (0, 7, 23)[count], checksum(wal))
    return prefix + struct.pack("<Q", checksum(prefix))


@unittest.skipUnless(__name__ == "__main__", "needs wrapped Hybrid writer and native reader")
class HybridCrashRecovery(unittest.TestCase):
    def write(self, root, index, fault=""):
        return subprocess.run([writer], cwd=root, input=BATCHES[index], capture_output=True,
                              env={**os.environ, "CB_TEST_FAULT": fault}, timeout=30)

    def accepted(self, run, index):
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, (b"1\n", b"3\n")[index])

    def replay(self, root, count):
        # The first rename initializes an empty committed prefix. A missing
        # manifest has no readable snapshot even when the WAL file exists.
        head = root / "HYBRID.MANIFEST"
        run = subprocess.run([reader], cwd=root, input=b"", capture_output=True, timeout=30)
        if count is None:
            self.assertFalse(head.exists())
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertEqual(run.stdout, b"")
        else:
            self.assertEqual(head.read_bytes(), manifest(count))
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout, b"".join(item[HEADER.size:] for item in BATCHES[:count]))

    def run_case(self, batch, event, mode):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            if batch:
                self.accepted(self.write(root, 0), 0)
            trace = TRACE[batch]
            run = self.write(root, batch, f"{mode}{event + 1}")
            self.assertTrue(run.stderr.startswith(trace[:event + 1]), run.stderr)
            if mode == "S":
                self.accepted(run, batch)
                self.assertEqual(run.stderr, trace[:event] + b"W" + trace[event:])
            else:
                self.assertEqual(run.returncode, 1 if mode == "E" else -signal.SIGKILL, run.stderr)
                self.assertEqual(run.stdout, b"")

            # A rename may be visible even when the following directory sync
            # failed. The number of completed renames determines visibility.
            completed = len(trace) if mode == "S" else event + (mode == "A")
            renames = trace[:completed].count(b"R")
            visible = (1, 2) if batch else (None, 0, 1)
            count = visible[renames]
            self.replay(root, count)

            # The child has been reaped. This test exclusively owns the store.
            (root / "HYBRID.WRITER").unlink(missing_ok=True)
            retry = self.write(root, batch)
            self.accepted(retry, batch)
            if count == batch + 1:
                self.assertNotIn(b"W", retry.stderr)
                self.assertNotIn(b"R", retry.stderr)
            self.replay(root, batch + 1)
            self.assertEqual((root / "HYBRID.WAL").read_bytes(), b"".join(BATCHES[:batch + 1]))

    def test_publication_faults(self):
        with TemporaryDirectory() as directory:
            for batch, trace in enumerate(TRACE):
                run = self.write(Path(directory), batch)
                self.accepted(run, batch)
                self.assertEqual(run.stderr, trace)
        for batch, label in enumerate(("first", "second")):
            trace = TRACE[batch]
            cases = [(i, mode) for i, op in enumerate(trace)
                     for mode in ("BAEST" if op == ord("W") else "BAE")]
            print(f"hybrid {label} events={trace.decode()} cases={len(cases)}")
            for event, mode in cases:
                with self.subTest(batch=label, call=event + 1, mode=mode):
                    self.run_case(batch, event, mode)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    writer, reader = args.writer.resolve(), args.reader.resolve()
    native_main(argv=[__file__])
