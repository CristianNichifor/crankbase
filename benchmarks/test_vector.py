# SPDX-License-Identifier: Apache-2.0
"""Check both native projections against Python's unbounded integer sums."""

import argparse
from array import array
from ctypes import c_uint64
from pathlib import Path
import random
import unittest

if __package__:
    from .test_pages import POISON, STRIDE, binding
else:
    from test_pages import POISON, STRIDE, binding


@unittest.skipUnless(__name__ == "__main__", "needs native vector build directory")
class NativeVector(unittest.TestCase):
    def check_page(self, records, column=1):
        # Put the projected values at the end of the page. Unused rows
        # deliberately qualify and carry a value that would poison the sum.
        rows = len(records)
        page = (c_uint64 * ((column + 1) * STRIDE))()
        if column:
            page[column * STRIDE:] = [POISON] * STRIDE
        for lane, (key, value) in enumerate(records):
            page[lane] = key
            if column:
                page[column * STRIDE + lane] = value
        snapshot = bytes(page)
        selected = [value if column else key for key, value in records if key < 256]
        total = sum(selected)
        for scan in (native.cb_scalar, native.cb_vector):
            with self.subTest(scan=scan.__name__, rows=rows, column=column):
                output = array("Q", [41, 42])
                if total > POISON:
                    with self.assertRaises(native.ScanError) as error:
                        scan(page, rows, column, output)
                    self.assertEqual(error.exception.name, "Overflow")
                    self.assertEqual(list(output), [41, 42])
                else:
                    scan(page, rows, column, output)
                    self.assertEqual(list(output), [len(selected), total])
                self.assertEqual(bytes(page), snapshot)

    def test_all_live_lengths(self):
        rng = random.Random(0xCB03)
        keys = [0, 255, 256, 257, 1 << 63, POISON]
        records = []
        for _ in range(STRIDE):
            key = rng.choice(keys)
            records.append((key, rng.getrandbits(55) if key < 256 else POISON))
            self.check_page(records)
        self.check_page(records, 0)
        self.check_page(records[:-1], 1499)
        self.check_page(records, 1499)

    def test_unsigned_threshold(self):
        self.check_page([(256, POISON), (1 << 63, POISON), (POISON, POISON)])
        self.check_page([(255, 7), (0, 3), (255, 1)])
        self.check_page([(255, POISON), (256, 1), (0, 0)])

    def test_sum_boundaries(self):
        # Exact limit, horizontal overflow, each SIMD lane, then scalar tail.
        for values in (
            [1 << 63, (1 << 63) - 1],
            [1 << 63, 1 << 63],
            [POISON, 0, 1, 0],
            [0, POISON, 0, 1],
            [POISON - 1, 1, 1],
        ):
            with self.subTest(values=values):
                self.check_page([(0, value) for value in values])

    def test_rejected_calls_preserve_output(self):
        for scan in (native.cb_scalar, native.cb_vector):
            for cells, column, slots, name in (
                (STRIDE - 1, 0, 2, "BadPage"),
                (STRIDE, 1, 2, "BadColumn"),
                (STRIDE, 0, 1, "BadOutput"),
                (STRIDE, 0, 3, "BadOutput"),
            ):
                with self.subTest(scan=scan.__name__, error=name, slots=slots):
                    output = array("Q", [42]) * slots
                    with self.assertRaises(native.ScanError) as error:
                        scan([1] * cells, 1, column, output)
                    self.assertEqual(error.exception.name, name)
                    self.assertEqual(list(output), [42] * slots)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    native = binding("vector", parser.parse_args().directory)
    native_main(argv=[__file__])
