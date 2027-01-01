# SPDX-License-Identifier: Apache-2.0
"""Exercise the native adaptive codec against a separately constructed block."""

from array import array
from pathlib import Path
import random
import sys
import unittest

from density import MASK, block, candidates, corpus
from test_pages import binding


@unittest.skipUnless(__name__ == "__main__", "needs native adaptive codec")
class NativeDensity(unittest.TestCase):
    def compare(self, values):
        name, expected = min(candidates(values), key=lambda pair: len(pair[1]))
        output = array("Q", [MASK]) * (len(values) + 3)
        used = native.cb_density_encode(values, output)
        self.assertEqual(used, len(expected))
        self.assertEqual(list(output), expected + [MASK] * (len(output) - used))
        restored = array("Q", [MASK ^ v for v in values])
        native.cb_density_decode(expected, restored)
        self.assertEqual(list(restored), values)
        return name

    def reject(self, words, rows):
        output = array("Q", range(rows))
        with self.assertRaises(native.DensityError):
            native.cb_density_decode(words, output)
        self.assertEqual(list(output), list(range(rows)))

    def test_every_length_and_width(self):
        rng = random.Random(0xCB15)
        for rows in range(1, 257):
            for width in (0, 1, 9, 17, 33, 63, 64):
                data = [rng.getrandbits(width) for _ in range(rows)]
                self.compare(data)
                self.compare([MASK - v for v in data])
        for width in range(1, 65):
            values = [0, (1 << width) - 1] + [rng.getrandbits(width) for _ in range(253)]
            self.compare(values)
            self.compare([MASK - v for v in values])

    def test_fallback_ties_and_constants(self):
        self.assertEqual({self.compare(values) for _, values in corpus()},
                         {"constant", "runs", "packed", "frame", "plain"})
        self.assertEqual(self.compare([1]), "plain")
        self.assertEqual(self.compare([MASK, MASK, 0, 0]), "plain")
        self.assertEqual(self.compare([1] * 64), "constant")
        self.assertEqual(self.compare([0] * 4 + [MASK] * 5), "runs")

    def test_corruption_and_wrong_rows(self):
        for _, values in corpus():
            _, words = min(candidates(values), key=lambda pair: len(pair[1]))
            for i in range(len(words)):
                damaged = words.copy()
                damaged[i] ^= 1 << (i % 64)
                self.reject(damaged, len(values))
            self.reject(words[:-1], len(values))
            self.reject(words + [0], len(values))
            self.reject(words, len(values) - 1)

    def test_invalid_resealed_blocks_are_atomic(self):
        for tag, payload in (
            (255, [1, 2]), (64, [1]), (0, [1]), (65, []), (65, [0]),
            (66, [5, 1, 4, 2]), (66, [4, 1, 4, 1]), (66, [8, 1, 0, 2]),
            (1, [1 << 8]), (2, [1]), (3, []), (3, [4, 0]),
            (67, [0, 0x55]), (67, [MASK, 0x55]), (67, [1, 0xff]),
            (68, [1, 1]), (130, [2, 3]),
        ):
            with self.subTest(tag=tag, payload=payload):
                self.reject(block(8, tag, payload), 8)
        self.reject([], 1)
        self.reject(block(0, 0, []), 0)
        self.reject(block(257, 0, []), 257)

    def test_invalid_capacity_is_atomic(self):
        for rows, slots in ((0, 2), (257, 259), (256, 257)):
            output = array("Q", [55]) * slots
            with self.assertRaises(native.DensityError):
                native.cb_density_encode([0] * rows, output)
            self.assertEqual(list(output), [55] * slots)


if __name__ == "__main__":
    from unit_report import native_main

    native = binding("density", Path(sys.argv[1]))
    native_main(argv=[__file__])
