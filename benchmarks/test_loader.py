# SPDX-License-Identifier: Apache-2.0
"""Run every load and read in a fresh process against a temporary store."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_store import FULL, MANIFEST, MAX, expected, segment_path, write_manifest, write_segment
else:
    from test_store import FULL, MANIFEST, MAX, expected, segment_path, write_manifest, write_segment

HEADER = struct.Struct("<4sHHIQ")


def request(batch_id, records):
    width = len(records[0])
    row = struct.Struct(f"<{width}Q")
    header = HEADER.pack(b"CBL1", width, 0, len(records), batch_id)
    return header + b"".join(row.pack(*record) for record in records)


def contents(path):
    stat = path.stat()
    return stat.st_ino, stat.st_mtime_ns, path.read_bytes()


@unittest.skipUnless(__name__ == "__main__", "needs native loader and reader")
class Loader(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.manifest = self.root / MANIFEST
        self.lock = self.root / "WRITER"

    def load(self, data, generation=None, discard_reply=False):
        before = {path: contents(path) for path in self.root.iterdir()}
        run = subprocess.run(
            [loader], cwd=self.root, input=data, timeout=30, stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL if discard_reply else subprocess.PIPE,
        )
        self.assertEqual(run.returncode, 1 if generation is None else 0, run.stderr[:240])
        if not discard_reply:
            self.assertEqual(run.stdout, b"" if generation is None else f"{generation}\n".encode())
        # A writer may only replace the manifest. Failed attempts can leave
        # new unreferenced files, but must preserve prior segment names.
        for path, state in before.items():
            if path != self.manifest or generation is None:
                self.assertEqual(contents(path), state, path.name)
        if generation is None and self.manifest not in before:
            self.assertFalse(self.manifest.exists())
        self.assertEqual(self.lock.exists(), self.lock in before)

    def retry(self, data, generation):
        before = contents(self.manifest)
        self.load(data, generation)
        self.assertEqual(contents(self.manifest), before)

    def reopen(self, batches):
        width = len(batches[0][0])
        for column in sorted({FULL, 0, width - 1}):
            run = subprocess.run([reader], cwd=self.root, input=struct.pack("<H", column),
                                 capture_output=True, timeout=30)
            result = expected(batches, column)
            self.assertEqual(run.returncode, 1 if result is None else 0, run.stderr[:240])
            self.assertEqual(run.stdout, result or b"")

    def check_bytes(self, published):
        # Only the choice of fresh segment IDs comes from the store. Rebuild
        # the remaining bytes from the original rows, including all padding.
        raw = self.manifest.read_bytes()
        with TemporaryDirectory() as directory:
            reference = Path(directory)
            entries = []
            for index, (batch_id, records) in enumerate(published):
                segment_id = struct.unpack_from("<Q", raw, (9 + 4 * index) * 8)[0]
                entry = write_segment(reference, batch_id, segment_id, records)
                entries.append(entry)
                self.assertEqual(segment_path(self.root, segment_id).read_bytes(),
                                 segment_path(reference, segment_id).read_bytes())
            width = len(published[0][1][0])
            write_manifest(reference, width, entries)
            self.assertEqual(raw, (reference / MANIFEST).read_bytes())

    def test_full_range_values(self):
        # Reopening for append must not require the all-cell sum to fit.
        first = [(MAX, MAX), (0, 1 << 63)]
        second = [(1, 0)]
        self.load(request(1, first), 1)
        self.load(request(2, second), 2)
        self.retry(request(1, first), 2)
        self.check_bytes([(1, first), (2, second)])
        self.reopen([first, second])

    def test_append_and_retry(self):
        first = [(i, 1234 + i) for i in range(257)]
        second = [(255, 7), (256, 8)]
        a, b = request(MAX, first), request(1, second)
        self.load(a, 1)
        self.reopen([first])
        self.retry(a, 1)
        # Keep the original manifest handle across the append. Replacement
        # must leave an already opened generation intact.
        with self.manifest.open("rb") as pinned:
            old = self.manifest.read_bytes()
            self.load(b, 2, discard_reply=True)
            self.assertEqual(pinned.read(), old)
        self.retry(b, 2)
        self.retry(a, 2)
        self.check_bytes([(MAX, first), (1, second)])
        self.reopen([first, second])
        for conflict in (
            request(1, second[::-1]), request(1, second[:1]), request(1, second * 2),
            request(MAX, first[:-1] + [(256, 0)]), request(1, [(255,), (256,)]),
            b[:-1], b + b"x",
        ):
            with self.subTest(length=len(conflict)):
                self.load(conflict)
        self.reopen([first, second])

    def test_invalid_input(self):
        valid = request(1, [(9, 8)])
        for data in (
            b"", valid[:HEADER.size - 1], valid[:-1], valid + b"x", b"CBL2" + valid[4:],
            HEADER.pack(b"CBL1", 2, 1, 1, 1) + valid[HEADER.size:],
            HEADER.pack(b"CBL1", 0, 0, 1, 1), HEADER.pack(b"CBL1", 1, 0, 0, 1),
            request(0, [(1,)]), request(1, [(0,) * 1501]),
        ):
            with self.subTest(header=data[:HEADER.size], length=len(data)):
                self.load(data)
        self.load(valid, 1)
        self.load(request(2, [(1,)]))
        second = request(2, [(2, 3)] * 257)
        self.load(second[:-1])
        self.load(second + b"x")
        self.reopen([[(9, 8)]])
        self.load(second, 2)

    def test_writer_and_orphans(self):
        data = request(3, [(3, 5)])
        self.lock.write_bytes(b"held")
        self.load(data)
        self.lock.unlink()
        for segment in (1, 2):
            segment_path(self.root, segment).write_bytes(b"unpublished")
        self.load(data, 1)
        self.check_bytes([(3, [(3, 5)])])
        self.reopen([[(3, 5)]])
        self.lock.write_bytes(b"held")
        self.load(request(4, [(2, 7)]))
        self.reopen([[(3, 5)]])

    def test_damaged_snapshot(self):
        first = request(1, [(0, 2)])
        second = request(2, [(1, 3)])
        third = request(3, [(2, 4)])
        self.load(first, 1)
        self.load(second, 2)
        # Damage the first segment while retrying the second. An exact match
        # for that ID cannot excuse corruption elsewhere in the snapshot.
        first_id = struct.unpack_from("<Q", self.manifest.read_bytes(), 9 * 8)[0]
        for path in (self.manifest, segment_path(self.root, first_id)):
            original = path.read_bytes()
            for damage in (original[:-1], original[:-1] + bytes([original[-1] ^ 1])):
                with self.subTest(path=path.name, size=len(damage)):
                    path.write_bytes(damage)
                    self.load(second)
                    self.load(third)
            path.write_bytes(original)
        self.load(third, 3)

    def test_old_nonprojected_corruption(self):
        first = [(256, 42)]
        second = request(2, [(1, 3)])
        third = request(3, [(2, 4)])
        self.load(request(1, first), 1)
        self.load(second, 2)
        self.retry(second, 2)

        # Flip a live value in column one, outside the key projection and
        # on a rejected row. The length, header and zero padding stay valid.
        first_id = struct.unpack_from("<Q", self.manifest.read_bytes(), 9 * 8)[0]
        oldest = segment_path(self.root, first_id)
        original = oldest.read_bytes()
        damaged = bytearray(original)
        damaged[80 + 256 * 8] ^= 1
        oldest.write_bytes(damaged)
        names = set(self.root.iterdir())
        for operation, data in (("retry", second), ("append", third)):
            with self.subTest(operation=operation):
                self.load(data)
                self.assertEqual(set(self.root.iterdir()), names)

        oldest.write_bytes(original)
        self.retry(second, 2)
        self.load(third, 3)

    def test_exhausted_names(self):
        for segment in range(1, 513):
            segment_path(self.root, segment).write_bytes(b"orphan")
        self.load(request(1, [(1,)]))

    def test_generation_limit(self):
        descriptors = [write_segment(self.root, i, i, [(i,)]) for i in range(1, 257)]
        write_manifest(self.root, 1, descriptors)
        self.retry(request(256, [(256,)]), 256)
        self.load(request(257, [(257,)]))
        self.reopen([[(i,)] for i in range(1, 257)])

    def test_chunk(self):
        first = [(i % 1024,) for i in range(65_536)]
        tail = [(7,)]
        self.load(request(1, first + tail))
        self.load(request(1, first), 1)
        self.load(request(2, tail), 2)
        self.reopen([first, tail])

    def test_wide(self):
        wide = [tuple(range(1500)), tuple(reversed(range(1500)))]
        self.load(request(1, wide), 1)
        self.retry(request(1, wide), 1)
        self.reopen([wide])


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("loader", type=Path)
    parser.add_argument("reader", type=Path)
    args, test_args = parser.parse_known_args()
    loader, reader = args.loader.resolve(), args.reader.resolve()
    native_main(argv=[__file__, *test_args])
