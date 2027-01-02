# SPDX-License-Identifier: Apache-2.0
"""Check filtered text and bytes with independent row and persisted byte models."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_catalog import evolved
from test_typed_delta import numeric_payloads, packed_page, page_blocks, reseal
from test_typed_page import framed
from test_typed_publication import invoke
from test_typed_store import COLUMNS, manifest, words

MAX = 2**64 - 1
LIMIT = 2**20


def encode(rows):
    keys, labels, blobs, scores = zip(*rows, strict=True)
    missing = sum((value is None) << i for i, value in enumerate(scores))
    raw = numeric_payloads(keys, [v or 0 for v in scores],
                           missing.to_bytes((len(rows) + 7) // 8, "little"), labels, blobs)
    return framed(raw), packed_page(evolved(), raw, COLUMNS)


@unittest.skipUnless(__name__ == "__main__", "needs native typed_store")
class TypedProjection(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-typed-projection-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "CATALOG").write_bytes(evolved())
        self.rows = []
        self.pages = []

    def append(self, rows, command=b"append"):
        payload, page = encode(rows)
        i = len(self.pages)
        result = invoke(program, self.root, command, words(i) + payload)
        self.assertEqual((result.returncode, result.stdout), (0, b""), result.stderr[:240])
        self.assertEqual((self.root / f"PAGE.{i}").read_bytes(), page)
        self.pages.append(page)
        self.rows.extend(rows)
        return page_blocks(page, 4)

    def check_projection(self, key, low, high, column, read=None):
        # The expected records come straight from the original tuples, never
        # through a page decoder. Ordinals span skipped pages and short tails.
        hits = [(i, row[column - 1]) for i, row in enumerate(self.rows)
                if row[key - 1] is not None and low <= row[key - 1] <= high]
        records = b"".join(words(i, MAX) if item is None else words(i, len(item)) + item
                           for i, item in hits)
        command = b"sel" if read is None else b"zsl"
        if read is None:
            read = range(len(self.pages))
        size = sum(len(self.pages[i]) for i in read)
        header = words(len(hits), len(read), len(self.pages) - len(read), size,
                       sum(map(len, self.pages)) - size)
        result = invoke(program, self.root, command, words(key, low, high, column))
        self.assertEqual(result.returncode, 0, result.stderr[:240])
        self.assertEqual(result.stdout, header + records)
        return len(result.stdout)

    def reject(self, payload, command=b"sel"):
        result = invoke(program, self.root, command, payload)
        self.assertEqual((result.returncode, result.stdout), (1, b""), result.stderr[:240])

    def test_dictionary_and_direct_offsets_cross_boundaries(self):
        names = [None, b"", "Zürich".encode(), b"Oslo", b"x\x00y", b"London"]
        rows = [(i + 1_000_000, names[i % len(names)], bytes([i, 0, 255]),
                 None if i % 11 == 0 else i % 16) for i in range(256)]
        blocks = self.append(rows)
        self.assertEqual(blocks[1][64], 1)
        self.assertEqual(blocks[2][64], 0)
        self.append([(MAX, b"", None, 0), (0, None, b"", None)])
        for field, low, high in [(1, 0, MAX), (1, 1_000_063, 1_000_128), (1, MAX, MAX),
                                 (4, 0, 0), (4, 6, 12), (4, 123, 123), (4, 7, 6)]:
            for column in (2, 3):
                with self.subTest(field=field, low=low, high=high, column=column):
                    self.check_projection(field, low, high, column)
                    self.check_projection(field, low, high, column, [0, 1])

    def test_zero_width_codes_and_zone_skips_keep_physical_ordinals(self):
        blocks = self.append([(i, None, b"", None) for i in range(65)], b"zwrite")
        self.assertEqual(blocks[1][41], 1)
        self.assertEqual(blocks[2][41], 1)
        self.append([(i, b"x", None, i) for i in range(100, 103)])
        self.append([(i, b"last", b"\xff", 0) for i in range(200, 202)])
        for target in (2, 3):
            self.check_projection(1, 0, 64, target, [0])
            self.check_projection(1, 2, 201, target, [0, 1, 2])
            self.check_projection(4, 0, 102, target, [1, 2])
        (self.root / "PAGE.1").unlink()
        self.check_projection(4, 0, 0, 2, [2])
        self.reject(words(4, 0, 0, 2))
        self.reject(words(4, 0, 100, 2), b"zsl")

    def test_invalid_queries_fail_even_if_all_zones_disjoint(self):
        self.append([(3, b"abc", b"", 3)], b"zwrite")
        valid = words(1, 4, 5, 2)
        for command in (b"sel", b"zsl"):
            for bad in (b"", valid[:-1], valid + b"x", words(0, 4, 5, 2), words(2, 4, 5, 3),
                        words(MAX, 4, 5, 3), words(1, 4, 5, 0), words(1, 4, 5, 4), words(1, 4, 5, MAX)):
                self.reject(bad, command)

    def test_damaged_last_page_with_no_hits_withholds_earlier_results(self):
        self.append([(0, b"earlier", b"", 0)])
        blocks = self.append([(i + 10, b"test", bytes([i]), i) for i in range(256)])
        page = self.pages[-1]
        bad = [page[:-1], page[:-1] + bytes([page[-1] ^ 1])]
        for i in range(4):
            wrong = list(blocks)
            # Reseal both the page and the manifest. Invalid encoding modes
            # in unrelated columns must still be rejected on a touched page.
            wrong[i] = blocks[i][:64] + b"\x7f" + blocks[i][65:]
            bad.append(reseal(page[:48] + framed(wrong) + page[-8:]))
        for changed in bad:
            (self.root / "PAGE.1").write_bytes(changed)
            (self.root / "PAGES").write_bytes(manifest([self.pages[0], changed]))
            self.reject(words(1, 0, 0, 2))

    def test_exact_capacity_and_overflow_have_no_partial_output(self):
        # Each result contributes a 16-byte record header. The reply starts
        # with five words. Set the last value to land exactly on the cap.
        full = b"x" * 65535
        tail = b"y" * (LIMIT - 40 - 16 * 16 - 15 * len(full))
        row = (1, full, b"", 0)
        _, page = encode([row])
        for i in range(15):
            (self.root / f"PAGE.{i}").write_bytes(page)
        self.rows = [row] * 15 + [(1, tail, b"", 0)]
        self.pages = [page] * 15 + [encode(self.rows[-1:])[1]]
        (self.root / "PAGE.15").write_bytes(self.pages[-1])
        (self.root / "PAGES").write_bytes(manifest(self.pages))
        self.assertEqual(self.check_projection(1, 1, 1, 2), LIMIT)
        bigger = encode([(1, tail + b"z", b"", 0)])[1]
        (self.root / "PAGE.15").write_bytes(bigger)
        (self.root / "PAGES").write_bytes(manifest(self.pages[:-1] + [bigger]))
        self.reject(words(1, 1, 1, 2))
        self.pages[-1] = bigger
        self.check_projection(1, 2, 2, 2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("output", type=Path)
    program = parser.parse_args().output.resolve() / "typed_store/program"
    from unit_report import native_main
    native_main(argv=[__file__])
