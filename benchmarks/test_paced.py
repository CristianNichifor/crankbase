# SPDX-License-Identifier: Apache-2.0
"""Compare archive streams at slice boundaries and reject invalid committed histories."""

import argparse
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter_ns
import unittest

if __package__:
    from .test_updates import SIZE, export, manifest, packet
else:
    from test_updates import SIZE, export, manifest, packet


@unittest.skipUnless(__name__ == "__main__", "needs native paced, archive and blocked programs")
class ArchiveSlices(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Path(directory.name)
        self.head = self.store / "VERSIONS.MANIFEST"
        self.wal = self.store / "VERSIONS.WAL"

    def run_all(self, expected=None):
        for program in (paced, archive, blocked):
            with self.subTest(program=program.parent.name):
                start = perf_counter_ns()
                result = subprocess.run([program], cwd=self.store, capture_output=True, timeout=30)
                elapsed = perf_counter_ns() - start
                self.assertEqual(result.returncode, 1 if expected is None else 0, result.stderr)
                self.assertEqual(result.stdout, expected or b"")
                if expected and program == paced:
                    # Each pass admits up to 32 records immediately. The same
                    # deadline spans both passes, so only the last slice has
                    # no following wait. This is a lower bound on admission.
                    count = (len(expected) - 20) // (SIZE - 20)
                    last = (count - 1) % 32 + 1
                    self.assertGreaterEqual(elapsed, (2 * count - last) * SIZE * 10**9 // (256 * 1024**2))

    def test_partial_and_full_slices_ignore_unpublished_suffix(self):
        frames = [packet(i % 7, i // 7 + 1, i + 1) for i in range(129)]
        for count in (1, 31, 32, 33, 64, 129):
            with self.subTest(count=count):
                log = b"".join(frames[:count])
                self.head.write_bytes(manifest(log, count))
                self.wal.write_bytes(log + b"unpublished")
                self.run_all(export(frames[:count]))

    def test_late_damage_emits_no_header(self):
        frames = [packet(0, i, i) for i in range(1, 34)]
        log = b"".join(frames)
        self.head.write_bytes(manifest(log, len(frames)))
        self.wal.write_bytes(log[:-1])
        self.run_all()
        self.wal.write_bytes(log[:-1] + bytes([log[-1] ^ 1]))
        self.run_all()
        # Even with a correct digest a new slice cannot skip a key version.
        wrong = b"".join(frames[:-1]) + packet(0, 34, 33)
        self.head.write_bytes(manifest(wrong, len(frames)))
        self.wal.write_bytes(wrong)
        self.run_all()

    def test_empty_history(self):
        self.wal.write_bytes(b"")
        self.head.write_bytes(manifest(b"", 0))
        self.run_all()


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("paced", "archive", "blocked"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    paced, archive, blocked = (path.resolve() for path in (args.paced, args.archive, args.blocked))
    native_main(argv=[__file__])
