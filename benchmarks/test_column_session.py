# SPDX-License-Identifier: Apache-2.0
"""Exercise the streaming Column writer and compare fresh readers with a row model."""

import argparse
from pathlib import Path
import select
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_indexed_loader import indexed
    from .test_loader import HEADER, contents, request
    from .test_store import ALL, FULL, MANIFEST, expected, segment_path, write_manifest, write_segment
else:
    from test_indexed_loader import indexed
    from test_loader import HEADER, contents, request
    from test_store import ALL, FULL, MANIFEST, expected, segment_path, write_manifest, write_segment


def replies(*generations):
    return struct.pack(f"<{len(generations)}Q", *generations)


@unittest.skipUnless(__name__ == "__main__", "needs native Column session, loader and both readers")
class ColumnSession(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-column-session-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.manifest = self.root / MANIFEST
        self.lock = self.root / "WRITER"

    def invoke(self, program, data, result=b"", status=0):
        run = subprocess.run([program], cwd=self.root, input=data, capture_output=True, timeout=30)
        self.assertEqual((run.returncode, run.stdout), (status, result), run.stderr[:240])

    def snapshot(self):
        return {p.name: contents(p) for p in self.root.iterdir()}

    def check_readers(self, batches, indexed_all=True):
        self.invoke(reader, ALL, expected(batches, FULL))
        for column in sorted({0, len(batches[0][0]) - 1}):
            data = struct.pack("<H", column)
            result = expected(batches, column)
            self.invoke(reader, data, result)
            self.invoke(selective, data, result if indexed_all else b"", 0 if indexed_all else 1)

    def start(self):
        proc = subprocess.Popen([session], cwd=self.root, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)

        self.addCleanup(stop)
        return proc

    def send(self, proc, data, generation):
        proc.stdin.write(data)
        proc.stdin.flush()
        self.assertTrue(select.select([proc.stdout], [], [], 10)[0], "no acknowledgement before EOF")
        self.assertEqual(proc.stdout.read1(8), replies(generation))
        self.assertIsNone(proc.poll())

    def finish(self, proc, extra=b"", status=0):
        out, err = proc.communicate(extra, timeout=10)
        self.assertEqual((proc.returncode, out), (status, b""), err[:240])
        self.assertFalse(self.lock.exists())

    def test_fragmented_input_lock_visibility_and_reopen(self):
        a, b = [(255, 7), (256, 8)], [(0, 3)]
        first, second = indexed(4, a), indexed(9, b)
        proc = self.start()
        for part in (first[:1], first[1:19], first[19:-1]):
            proc.stdin.write(part)
            proc.stdin.flush()
            self.assertFalse(select.select([proc.stdout], [], [], 0.02)[0])
        self.send(proc, first[-1:], 1)
        self.assertTrue(self.lock.exists())
        self.check_readers([a])
        before = self.snapshot()
        self.invoke(loader, second, status=1)
        self.invoke(session, second, status=1)
        self.assertEqual(self.snapshot(), before)
        self.send(proc, second, 2)
        self.check_readers([a, b])
        before = self.snapshot()
        self.send(proc, first, 2)
        self.send(proc, second, 2)
        self.assertEqual(self.snapshot(), before)
        self.finish(proc)
        before = self.snapshot()
        self.invoke(session, second + first, replies(2, 2))
        self.assertEqual(self.snapshot(), before)
        self.check_readers([a, b])

    def test_mixed_stream_backfill_and_boundary_pages(self):
        a = [(i, 2 * i, 3 * i) for i in range(257)]
        b, c = [(255, 7, 9)], [(256, 1, 3)] * 256
        self.invoke(loader, indexed(8, a), b"1\n")
        plain, third = request(5, b), indexed(3, c)
        self.invoke(session, plain + third + plain, replies(2, 3, 3))
        self.check_readers([a, b, c], indexed_all=False)
        before = contents(self.manifest)
        self.invoke(session, indexed(5, b) + request(8, a), replies(3, 3))
        self.assertEqual(contents(self.manifest), before)
        self.check_readers([a, b, c])

    def test_empty_truncated_invalid_and_conflicting_requests(self):
        self.invoke(session, b"")
        self.assertEqual(list(self.root.iterdir()), [])
        rows = [(1, 2)]
        first, second = indexed(1, rows), request(2, rows)
        for bad in (first[:19], first[:-1], b"CBL2" + first[4:], HEADER.pack(b"CBI1", 1, 0, 0, 1)):
            with self.subTest(initial=bad):
                self.invoke(session, bad, status=1)
                self.assertFalse(self.manifest.exists())
                self.assertFalse(self.lock.exists())
        # The completed request remains visible even if the next one fails.
        self.invoke(session, first + second[:6], replies(1), status=1)
        for bad in (second[:-1], b"x", request(2, [(7,)]), indexed(1, [(1, 3)]),
                    request(1, rows * 2), indexed(0, rows)):
            with self.subTest(next_request=bad):
                before = contents(self.manifest)
                self.invoke(session, first + bad, replies(1), status=1)
                self.assertFalse(self.lock.exists())
                self.assertEqual(contents(self.manifest), before)
                self.check_readers([rows])
        self.invoke(loader, second, b"2\n")

    def test_reject_corrupt_prefix_before_append(self):
        self.invoke(loader, indexed(1, [(4, 9)]), b"1\n")
        path = segment_path(self.root, 1)
        damaged = bytearray(path.read_bytes())
        damaged[80] ^= 1
        path.write_bytes(damaged)
        before = self.snapshot()
        self.invoke(session, indexed(2, [(5, 6)]), status=1)
        self.assertEqual(self.snapshot(), before)

    def test_manifest_swap_with_same_width_and_generation(self):
        proc = self.start()
        self.send(proc, request(1, [(42,)]), 1)
        # Simulate an out-of-protocol replacement with a valid different snapshot.
        other = [(77,)]
        write_manifest(self.root, 1, [write_segment(self.root, 9, 9, other)])
        replacement = contents(self.manifest)
        self.finish(proc, request(2, [(2,)]), status=1)
        self.assertEqual(contents(self.manifest), replacement)
        self.check_readers([other], indexed_all=False)

    def test_reuse_full_width_buffers(self):
        row = tuple(range(1500))
        data = b"".join(indexed(i, [row]) for i in range(1, 4))
        self.invoke(session, data, replies(1, 2, 3))
        self.check_readers([[row]] * 3)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("session", "loader", "reader", "selective"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    session, loader, reader, selective = (p.resolve() for p in
                                         (args.session, args.loader, args.reader, args.selective))
    native_main(argv=[__file__])
