# SPDX-License-Identifier: Apache-2.0
"""Interrupt compact checkpoint replacement while retaining an acknowledged Hybrid tail."""

import argparse
import os
from pathlib import Path
import signal
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_hybrid import batch, manifest
    from .test_loader import contents
    from .test_store import checksum, pack
else:
    from test_hybrid import batch, manifest
    from test_loader import contents
    from test_store import checksum, pack

TRACE = b"DWFRDD"
WIDTH = 1500


def invoke(root, program, data=b"", fault=""):
    return subprocess.run([program], cwd=root, input=data, capture_output=True,
                          env={**os.environ, "CB_TEST_FAULT": fault}, timeout=30)


def snapshot(rows, log, batch_id):
    header = pack([0x31504348, 1]) + manifest(log, WIDTH, len(rows), batch_id)
    body = header + b"".join(pack(column) for column in zip(*rows, strict=True))
    return body + pack([checksum(body)]), b"".join(pack(row) for row in rows)


@unittest.skipUnless(__name__ == "__main__", "needs Hybrid writer, wrapped checkpoint and restore")
class CheckpointRecovery(unittest.TestCase):
    def accepted(self, process, count):
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stdout, f"{count}\n".encode())

    def replay(self, root, expected, hot):
        checkpoint, payload = expected
        self.assertEqual((root / "HYBRID.CHECKPOINT").read_bytes(), checkpoint)
        restored = invoke(root, restore)
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(restored.stdout, payload)
        for path, before in hot.items():
            self.assertEqual(contents(path), before)

    def test_interrupted_replacement(self):
        rows = [tuple(i * WIDTH + col for col in range(WIDTH)) for i in range(17)]
        first, rest = batch(7, rows[:1]), batch(23, rows[1:])
        old = snapshot(rows[:1], first, 7)
        new = snapshot(rows, first + rest, 23)
        cases = [(i, mode) for i, op in enumerate(TRACE)
                 for mode in ("BAEST" if op == ord("W") else "BAE")]
        for event, mode in cases:
            with self.subTest(call=event + 1, mode=mode), TemporaryDirectory() as directory:
                root = Path(directory)
                self.accepted(invoke(root, hybrid, first), 1)
                self.accepted(invoke(root, wrapped), 1)
                self.accepted(invoke(root, hybrid, rest), 17)
                hot = {root / name: contents(root / name) for name in ("HYBRID.WAL", "HYBRID.MANIFEST")}
                self.replay(root, old, hot)

                run = invoke(root, wrapped, fault=f"{mode}{event + 1}")
                self.assertTrue(run.stderr.startswith(TRACE[:event + 1]), run.stderr)
                if mode == "S":
                    self.accepted(run, 17)
                    self.assertEqual(run.stderr, TRACE[:event] + b"W" + TRACE[event:])
                else:
                    self.assertEqual(run.returncode, 1 if mode == "E" else -signal.SIGKILL, run.stderr)
                    self.assertEqual(run.stdout, b"")

                # A rename is visible even if the following directory sync failed.
                completed = len(TRACE) if mode == "S" else event + (mode == "A")
                visible = new if b"R" in TRACE[:completed] else old
                for _ in range(2):
                    self.replay(root, visible, hot)

                # Only this test owns the directory, and the child has been reaped.
                (root / "HYBRID.CHECKPOINT.WRITER").unlink(missing_ok=True)
                for _ in range(2):
                    retry = invoke(root, wrapped)
                    self.accepted(retry, 17)
                    self.assertEqual(retry.stderr, TRACE)
                    self.replay(root, new, hot)
        print(f"checkpoint prior=1 next=17 events={TRACE.decode()} cases={len(cases)}")


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hybrid", type=Path)
    parser.add_argument("wrapped_checkpoint", type=Path)
    parser.add_argument("restore", type=Path)
    args = parser.parse_args()
    hybrid = args.hybrid.resolve()
    wrapped = args.wrapped_checkpoint.resolve()
    restore = args.restore.resolve()
    native_main(argv=[__file__])
