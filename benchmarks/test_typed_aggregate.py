# SPDX-License-Identifier: Apache-2.0
"""Compare filtered sums on reopened adaptive pages with Python integers."""

import argparse
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from test_catalog import evolved
from test_typed_delta import numeric_payloads, packed_page, page_blocks, reseal
from test_typed_page import framed
from test_typed_publication import invoke
from test_typed_store import COLUMNS, manifest, words

MAX = (1 << 64) - 1


def payloads(keys, values):
    n = len(keys)
    missing = sum((v is None) << i for i, v in enumerate(values))
    return numeric_payloads(keys, [v or 0 for v in values], missing.to_bytes((n + 7) // 8, "little"),
                            [b"Paris"] * n, [None] * n)


@unittest.skipUnless(__name__ == "__main__", "needs native typed_store")
class TypedAggregate(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-typed-aggregate-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "CATALOG").write_bytes(evolved())
        self.rows = []
        self.pages = []

    def append(self, keys, values):
        raw = payloads(keys, values)
        i = len(self.pages)
        result = invoke(program, self.root, b"append", words(i) + framed(raw))
        self.assertEqual((result.returncode, result.stdout), (0, b""), result.stderr[:240])
        self.rows.extend({1: k, 4: v} for k, v in zip(keys, values, strict=True))
        page = (self.root / f"PAGE.{i}").read_bytes()
        self.assertEqual(page, packed_page(evolved(), raw, COLUMNS))
        self.pages.append(page)
        return page_blocks(page, 4)[3][32 + (len(keys) + 7) // 8:]

    def check_sum(self, key, low, high, measure):
        hits = [row[measure] for row in self.rows
                if row[key] is not None and low <= row[key] <= high]
        present = [v for v in hits if v is not None]
        total = sum(present)
        expected = words(len(hits), len(present), total & MAX, total >> 64)
        result = invoke(program, self.root, b"sum", words(key, low, high, measure))
        self.assertEqual((result.returncode, result.stdout), (0, expected), result.stderr[:240])

    def reject(self, payload):
        result = invoke(program, self.root, b"sum", payload)
        self.assertEqual((result.returncode, result.stdout), (1, b""), result.stderr[:240])

    def test_density_modes_delta_and_cross_page_carries(self):
        rng = random.Random(423)
        n = 256
        keys = [i % 71 for i in range(n)]
        for tag, values in [
            (0, [0] * n),
            (65, [MAX] * n),
            (66, [MAX] * 67 + [0] * 125 + [19] * 64),
            (64, [rng.getrandbits(64) for _ in keys]),
            (7, [rng.randrange(128) for _ in keys]),
            (73, [MAX - (i % 128) for i in range(n)]),
        ]:
            encoded = self.append(keys, values)
            self.assertEqual(encoded[:2], bytes([0, tag]))
        for step in (1, 5):
            encoded = self.append(keys, [MAX - (n - i) * step for i in range(n)])
            self.assertEqual(encoded[0], 1)
        self.append([MAX, 1, 2], [None, MAX, MAX])
        for low, high in [(0, MAX), (9, 20), (0, 0), (70, 70), (MAX, MAX), (1, 0)]:
            for key, measure in [(1, 4), (4, 1), (4, 4), (1, 1)]:
                with self.subTest(key=key, measure=measure, low=low, high=high):
                    self.check_sum(key, low, high, measure)

    def test_null_predicate_null_sum_and_real_zero(self):
        self.append([1, 2, 3], [None, 0, MAX])
        self.append([1, 2, 3], [None, None, 1])
        for key in [1, 2, 3, 4]:
            self.check_sum(1, key, key, 4)
        self.check_sum(4, 0, 0, 1)
        self.check_sum(4, 0, MAX, 4)

    def test_invalid_queries(self):
        valid = words(1, 0, MAX, 4)
        self.reject(valid)
        self.append([5], [1])
        for payload in [valid[:-1], valid + b"x", b""]:
            self.reject(payload)
        for column in (0, 2, 3, MAX):
            self.reject(words(column, 0, 0, 4))
            self.reject(words(1, 0, 0, column))

    def test_late_corruption_even_when_page_has_no_hits(self):
        self.append([1], [MAX])
        keys = list(range(100, 356))
        values = [None] + [5] * 255
        self.append(keys, values)
        query = words(1, 1, 1, 4)
        last = self.pages[-1]
        blocks = page_blocks(last, 4)
        # Recompute page and manifest checksums to reach the block validators.
        damaged = [packed_page(evolved(), payloads(keys, values), COLUMNS, forced_modes={1: 0})]
        for index in range(4):
            changed = list(blocks)
            block = bytearray(changed[index])
            block[64] = 9  # Invalid mode after the 32-byte identity and bitmap.
            changed[index] = bytes(block)
            damaged.append(reseal(last[:48] + framed(changed) + last[-8:]))
        for page in damaged:
            (self.root / "PAGE.1").write_bytes(page)
            (self.root / "PAGES").write_bytes(manifest([self.pages[0], page]))
            self.reject(query)
        (self.root / "PAGE.1").write_bytes(last)
        (self.root / "PAGES").write_bytes(manifest(self.pages)[:-1])
        self.reject(query)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("output", type=Path)
    program = parser.parse_args().output.resolve() / "typed_store/program"
    from unit_report import native_main
    native_main(argv=[__file__])
