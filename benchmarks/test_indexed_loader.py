# SPDX-License-Identifier: Apache-2.0
"""Compare indexed ingestion with the standalone indexer and independent fixtures."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_loader import HEADER, contents, request
    from .test_selective import expected_sidecar, rewrite_index_crc, sidecar_path
    from .test_store import FULL, MANIFEST, expected, segment_path, write_manifest, write_segment
else:
    from test_loader import HEADER, contents, request
    from test_selective import expected_sidecar, rewrite_index_crc, sidecar_path
    from test_store import FULL, MANIFEST, expected, segment_path, write_manifest, write_segment


def indexed(batch, rows):
    return b"CBI1" + request(batch, rows)[4:]


@unittest.skipUnless(__name__ == "__main__", "needs native loader, readers and indexer")
class IndexedLoader(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-indexed-load-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def invoke(self, program, data, result=None):
        run = subprocess.run([program], cwd=self.root, input=data, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 1 if result is None else 0, run.stderr[:240])
        self.assertEqual(run.stdout, result or b"")

    def snapshot(self, omit=None):
        return {p.name: contents(p) for p in self.root.iterdir() if p != omit}

    def unchanged(self, data, result=None, repair=None):
        before = self.snapshot(repair)
        self.invoke(loader, data, result)
        self.assertEqual(self.snapshot(repair), before)

    def verify(self, batches):
        width = len(batches[0][0])
        with TemporaryDirectory() as directory:
            reference = Path(directory)
            entries = []
            manifest = (self.root / MANIFEST).read_bytes()
            for batch, rows in enumerate(batches, 1):
                # Fresh segment IDs are chosen by the loader. Derive every
                # other byte from the input rows and the independent model.
                segment = struct.unpack_from("<Q", manifest, 72 + 32 * (batch - 1))[0]
                entry = write_segment(reference, batch, segment, rows)
                entries.append(entry)
                self.assertEqual(segment_path(self.root, segment).read_bytes(),
                                 segment_path(reference, segment).read_bytes())
                self.assertEqual(sidecar_path(self.root, segment).read_bytes(),
                                 expected_sidecar(reference, entry, width))
            write_manifest(reference, width, entries)
            self.assertEqual(manifest, (reference / MANIFEST).read_bytes())
        self.invoke(reader, struct.pack("<H", FULL), expected(batches, FULL))
        for column in sorted({0, width - 1}):
            self.invoke(selective, struct.pack("<H", column), expected(batches, column))
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        self.invoke(indexer, b"", f"{len(batches)}\n".encode())
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)

    def test_stripes_and_short_final_page(self):
        batches = [[(i, i * 7, 8192 - i) for i in range(257)], [(1, 2, 3)] * 256]
        self.invoke(loader, indexed(1, batches[0]), b"1\n")
        first = sidecar_path(self.root, 1)
        original = contents(first)
        self.invoke(loader, indexed(2, batches[1]), b"2\n")
        self.assertEqual(contents(first), original)
        self.unchanged(indexed(1, batches[0]), b"2\n")
        self.unchanged(request(2, batches[1]), b"2\n")
        self.verify(batches)

    def test_wide(self):
        rows = [tuple(range(1500)), tuple(reversed(range(1500)))]
        self.invoke(loader, indexed(1, rows), b"1\n")
        self.unchanged(indexed(1, rows), b"1\n")
        self.verify([rows])

    def test_mixed_store_and_targeted_backfill(self):
        a, b, c = [(255,)], [(256,)], [(1,)]
        self.invoke(loader, request(1, a), b"1\n")
        self.invoke(loader, indexed(2, b), b"2\n")
        self.invoke(loader, request(3, c), b"3\n")
        first, second, third = (sidecar_path(self.root, i) for i in (1, 2, 3))
        self.assertEqual(list(self.root.glob("c*")), [second])
        self.invoke(reader, b"\0\0", expected([a, b, c], 0))
        self.invoke(selective, b"\0\0")
        self.unchanged(indexed(1, a), b"3\n", first)
        self.assertTrue(first.exists())
        self.invoke(selective, b"\0\0")
        self.unchanged(indexed(3, c), b"3\n", third)
        self.verify([a, b, c])

    def test_repair_only_after_exact_payload_and_eof(self):
        rows = [(0, 3), (256, 7)]
        data = indexed(1, rows)
        self.invoke(loader, data, b"1\n")
        path = sidecar_path(self.root, 1)
        original = path.read_bytes()
        wrong = bytearray(original)
        wrong[64] ^= 1
        for damage in (None, original[:-1], bytes(wrong), rewrite_index_crc(wrong)):
            with self.subTest(damage=damage):
                if damage is None:
                    path.unlink()
                else:
                    path.write_bytes(damage)
                for bad in (indexed(1, [(0, 3), (256, 8)]), data[:-1], data + b"x"):
                    self.unchanged(bad)
                self.unchanged(request(1, rows), b"1\n")
                self.unchanged(data, b"1\n", path)
                self.assertEqual(path.read_bytes(), original)
                self.unchanged(data, b"1\n")

    def test_malformed_new_batch(self):
        data = indexed(1, [(1, 2)])
        for bad in (b"CBI2" + data[4:], HEADER.pack(b"CBI1", 2, 1, 1, 1) + data[HEADER.size:],
                    indexed(0, [(1,)]), indexed(1, [(1,) * 1501]), data[:-1], data + b"x"):
            self.invoke(loader, bad)
            self.assertFalse((self.root / MANIFEST).exists())
            self.assertFalse(list(self.root.glob("c*")))
        self.invoke(loader, data, b"1\n")
        self.unchanged(indexed(2, [(2,)]))


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("loader", "selective", "reader", "indexer"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    loader, selective, reader, indexer = (p.resolve() for p in
                                          (args.loader, args.selective, args.reader, args.indexer))
    native_main(argv=[__file__])
