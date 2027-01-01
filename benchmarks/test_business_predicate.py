# SPDX-License-Identifier: Apache-2.0
"""Compare native masks with row-wise predicates over unencoded Python values."""

import math
import random
import struct
import subprocess
import sys
import unittest

from business_oracle import _density
import test_front_strings as strings


def encode(values):
    fallback = strings.encode(values)
    present = [v for v in values if v is not None]
    ids = {v: i for i, v in enumerate(dict.fromkeys(present))}
    if not 1 <= len(ids) <= 16:
        return fallback
    header = b"\x80" if len(present) == len(values) else b"\x82" + strings.bitmap(values)
    dictionary = bytes([len(ids)]) + b"".join(bytes([len(v)]) + v for v in ids)
    codes = sum(ids[v] << (4 * i) for i, v in enumerate(present))
    packed = header + dictionary + codes.to_bytes((len(present) + 1) // 2, "little")
    return min(fallback, packed, key=len)


def mask(hits):
    return sum(int(hit) << i for i, hit in enumerate(hits)).to_bytes((len(hits) + 7) // 8, "little")


@unittest.skipUnless(__name__ == "__main__", "needs native business predicate tool")
class BusinessPredicate(unittest.TestCase):
    def check(self, op, rows, literal, block, expected=None):
        request = op + struct.pack("<HB", rows, len(literal)) + literal + block
        result = subprocess.run([binary], input=request, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, int(expected is None), result.stderr[:240])
        self.assertEqual(result.stdout, expected or b"")

    def test_string_masks(self):
        rng = random.Random(901)
        pages = [[None], [b""], [None] * 256, [b""] * 255,
                 [b"a", None, b"", b"\xff\0"] * 63 + [None, b"a"],
                 [bytes([i % 16]) * 128 for i in range(256)],
                 [b"https://example.org/" + bytes([i]) for i in range(256)]]
        for rows in (7, 8, 9, 31, 32, 63, 64, 65, 127, 128, 129, 255, 256):
            for cardinality in (1, 3, 16, 17):
                table = [rng.randbytes(rng.randrange(1, 129)) for _ in range(cardinality)]
                pages.append([None if rng.random() < 0.3 else rng.choice(table) for _ in range(rows)])
        modes = set()
        for values in pages:
            block = encode(values)
            modes.add(block[0] & 192)
            path = bytes([bool(block[0] & 128)])
            sample = rng.choice([v for v in values if v is not None] or [b""])
            for op, literal, predicate in [
                (b"E", sample, lambda v: v == sample),
                (b"E", b"absent", lambda v: v == b"absent"),
                (b"N", sample, lambda v: v != sample),
                (b"P", sample[:2], lambda v: v.startswith(sample[:2])),
                (b"S", sample[-2:], lambda v: v.endswith(sample[-2:])),
                (b"Z", b"", lambda v: False),
                (b"V", b"", lambda v: True),
            ]:
                hits = [op == b"Z" if v is None else predicate(v) for v in values]
                with self.subTest(op=op, rows=len(values), tag=block[0]):
                    self.check(op, len(values), literal, block, path + mask(hits))
        self.assertEqual(modes, {0, 64, 128})

    def test_decimal_boundaries(self):
        rng = random.Random(902)
        for scale in (2, 4):
            for integers in ([0] * 256, [99999] * 256, [29] * 128 + [57] * 128,
                             [rng.randrange(100000) for _ in range(256)],
                             [rng.randrange(50000, 50100) for _ in range(256)]):
                block = bytes([4, scale]) + _density(integers)
                values = [i / 10**scale for i in integers]
                x = rng.choice(values)
                for cutoff in (-1.0, -0.0, 1000.0, x, math.nextafter(x, -math.inf),
                               math.nextafter(x, math.inf), rng.uniform(0, max(values))):
                    hits = [v >= cutoff for v in values]
                    self.check(b"G", 256, struct.pack("<d", cutoff), block, b"\x01" + mask(hits))

    def test_malformed(self):
        block = encode([b"a", b"b", b"a", None, b"b", b"a"])
        self.assertEqual(block, b"\x82\x08\x02\x01a\x01b\x10\x10\x00")
        for bad in (block[:-1], block + b"\0", block[:-1] + b"\x10",
                    block[:-1] + b"\x02", block.replace(b"b", b"a"),
                    block[:7] + b"\x01" + block[8:], b"\x82\x88" + block[2:]):
            self.check(b"Z", 6, b"", bad)
        density = _density([42] * 256)
        for bad in (b"\x04\x03" + density, b"\x04\x02" + density[:-1],
                    b"\x04\x02" + _density([100000] * 256),
                    b"\x04\x02" + _density([42] * 255),
                    b"\x04\x02" + density[:-1] + bytes([density[-1] ^ 1])):
            self.check(b"G", 256, bytes(8), bad)


if __name__ == "__main__":
    binary = sys.argv.pop(1)
    from unit_report import native_main
    native_main(argv=[__file__])
