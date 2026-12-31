# SPDX-License-Identifier: Apache-2.0
"""Build experimental segment fixtures independently and reopen each query."""

import argparse
from itertools import chain
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_query import FULL, MAX, STRIDE, answer
else:
    from test_query import FULL, MAX, STRIDE, answer

MANIFEST = "MANIFEST"
ALL = struct.pack("<H", FULL)


def checksum(words, state=14695981039346656037):
    for word in words:
        state = ((state ^ word) * 1099511628211) & MAX
    return state


def pack(words):
    return struct.pack(f"<{len(words)}Q", *words)


def segment_path(root, segment_id):
    return root / f"s{segment_id:016x}"


def write_segment(root, batch_id, segment_id, records):
    width = len(records[0])
    header = [0x31534243, 1, 1, 1, 1, 0, width, batch_id, segment_id, len(records)]
    state = checksum(header)
    with segment_path(root, segment_id).open("wb") as file:
        file.write(pack(header))
        for start in range(0, len(records), STRIDE):
            batch = records[start:start + STRIDE]
            for column in zip(*batch, strict=True):
                words = column + (0,) * (STRIDE - len(batch))
                file.write(pack(words))
                state = checksum(words, state)
    return batch_id, segment_id, len(records), state


def write_manifest(root, width, descriptors):
    words = [0x314D4243, 1, 1, 1, 1, 0, width, len(descriptors)]
    words.extend(chain.from_iterable(descriptors))
    (root / MANIFEST).write_bytes(pack([*words, checksum(words)]))


def expected(batches, projection):
    result = answer(chain.from_iterable(batches), projection)
    if result is None or projection != FULL:
        return result
    # Segments can each have a short final page. Chunks remain logical.
    fields = result.splitlines(keepends=True)
    physical = sum((len(batch) + STRIDE - 1) // STRIDE for batch in batches)
    fields[3] = f"{physical}\n".encode("ascii")
    return b"".join(fields)


@unittest.skipUnless(__name__ == "__main__", "needs hosted store executable")
class Store(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def invoke(self, data=ALL, result=None):
        run = subprocess.run([program], cwd=self.root, input=data, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 1 if result is None else 0, run.stderr[:240])
        self.assertEqual(run.stdout, result or b"")

    def publish(self, batches):
        width = len(batches[0][0])
        descriptors = [
            write_segment(self.root, 10 + i, 20 + i, batch)
            for i, batch in enumerate(batches)
        ]
        write_manifest(self.root, width, descriptors)
        return descriptors

    def check(self, batches, projections):
        for projection in projections:
            with self.subTest(projection=projection):
                self.invoke(struct.pack("<H", projection), expected(batches, projection))

    def test_reopen(self):
        batches = [[(255, 7), (256, 8)], [(0, 3)], [(i, 300 - i) for i in range(257)]]
        descriptors = self.publish(batches)
        # IDs need not be consecutive, small, or distinct across ID kinds.
        descriptors[1] = write_segment(self.root, 20, MAX, batches[1])
        write_manifest(self.root, 2, descriptors)
        segment_path(self.root, 21).write_bytes(b"broken orphan")
        self.check(batches, (FULL, 0, 1))
        for data in (b"", b"\x00", b"\x00\x00\x00", b"\x02\x00", b"\xfe\xff"):
            with self.subTest(stdin=data):
                self.invoke(data)

    def test_cross_segment_overflow(self):
        for first, last, projection in (
            ((MAX, 0), (1, 0), FULL),
            ((0, 1 << 62), (0, 1 << 62), FULL),
            ((0, MAX), (0, 1), 1),
            ((0, MAX - 1), (0, 1), 1),
        ):
            batches = [[first], [last]]
            self.publish(batches)
            self.check(batches, (projection,))

    def test_chunk_and_width(self):
        batches = [[(i % 1024,) for i in range(65_536)], [(255,)]]
        self.publish(batches)
        self.check(batches, (FULL, 0))
        batches = [[tuple(range(1500))], [tuple(reversed(range(1500)))]]
        self.publish(batches)
        self.check(batches, (FULL, 0, 1, 1499))
        self.publish([[(1,)] * 65_537])
        self.invoke()
        self.publish([[(1,) * 1501]])
        self.invoke()

    def test_generation_limit(self):
        batches = [[(i,)] for i in range(256)]
        self.publish(batches)
        self.check(batches, (FULL, 0))
        self.publish(batches + [[(42,)]])
        self.invoke()

    def test_file_damage(self):
        self.invoke()  # No manifest.
        self.publish([[(0, 1)], [(1, 2)]])
        for path in (self.root / MANIFEST, segment_path(self.root, 21)):
            original = path.read_bytes()
            path.unlink()
            with self.subTest(missing=path.name):
                self.invoke()
            for damaged in (b"", original[:7], original[:-1], original + b"x",
                            original + pack([0]), original[:-1] + bytes([original[-1] ^ 1])):
                with self.subTest(file=path.name, size=len(damaged)):
                    path.write_bytes(damaged)
                    self.invoke()
            path.write_bytes(original)

        # A projection must still validate an unselected column's live data.
        path = segment_path(self.root, 21)
        damaged = bytearray(path.read_bytes())
        damaged[(10 + STRIDE) * 8] ^= 1
        path.write_bytes(damaged)
        self.invoke(b"\x00\x00")

    def test_manifest_validation(self):
        descriptors = self.publish([[(1,)], [(2,)]])
        path = self.root / MANIFEST
        words = [word for word, in struct.iter_unpack("<Q", path.read_bytes())][:-1]
        for index, value in (
            (0, 0), (1, 2), (2, 2), (3, 2), (4, 2), (5, 1), (6, 0), (6, 2),
            (7, 1), (7, 3), (7, MAX), (10, 0), (10, 2), (10, MAX), (11, 0),
        ):
            with self.subTest(index=index, value=value):
                changed = words.copy()
                changed[index] = value
                path.write_bytes(pack([*changed, checksum(changed)]))
                self.invoke()
        write_manifest(self.root, 1, [])
        self.invoke()
        for batch, segment in ((0, 22), (12, 0), (10, 22), (10, 20)):
            with self.subTest(batch=batch, segment=segment):
                extra = write_segment(self.root, batch, segment, [(1,)])
                write_manifest(self.root, 1, [*descriptors, extra])
                self.invoke()

    def test_segment_validation(self):
        descriptors = self.publish([[(1, 7)], [(2, 8)]])
        path = segment_path(self.root, 21)
        words = [word for word, in struct.iter_unpack("<Q", path.read_bytes())]
        # Refresh both checksums to isolate header and canonical padding rules.
        for index, value in (
            (0, 0), (1, 2), (2, 2), (3, 2), (4, 2), (5, 1), (6, 1),
            (7, 12), (8, 22), (9, 2), (11, 1), (10 + 2 * STRIDE - 1, MAX),
        ):
            with self.subTest(index=index, value=value):
                changed = words.copy()
                changed[index] = value
                path.write_bytes(pack(changed))
                descriptors[1] = (11, 21, 1, checksum(changed))
                write_manifest(self.root, 2, descriptors)
                self.invoke()


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path)
    args, test_args = parser.parse_known_args()
    program = args.program.resolve()
    native_main(argv=[__file__, *test_args])
