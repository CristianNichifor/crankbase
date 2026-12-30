# SPDX-License-Identifier: Apache-2.0
"""Exercise the native reader and page builder via their generated bindings.

Run python3 benchmarks/test_pages.py READER_DIR WRITER_DIR after linking
each freestanding module.o as module.so beside its module_ctypes.py.
"""

import argparse
from array import array
import importlib.util
from pathlib import Path
import random
import unittest

STRIDE = 256
POISON = (1 << 64) - 1


def binding(name, directory):
    spec = importlib.util.spec_from_file_location(name, directory / "module_ctypes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def model(records, columns):
    selected = [record for record in records if record[0] < 256]
    total = sum(record[c] for record in records for c in columns)
    weighted = sum(record[c] * (c + 1) for record in selected for c in columns)
    return [len(records), len(columns), len(selected), total, weighted]


@unittest.skipUnless(__name__ == "__main__", "needs native reader and writer directories")
class NativePages(unittest.TestCase):
    def test_seeded_pages(self):
        rng = random.Random(0xCB01)
        shapes = [(1, 1), (7, 9), (8, 8), (9, 7), (255, 17), (256, 16), (3, 1500), (256, 1500)]
        shapes.extend((rng.randint(1, STRIDE), rng.randint(1, 40)) for _ in range(12))
        for rows, width in shapes:
            with self.subTest(rows=rows, width=width):
                records = [
                    [rng.choice((0, 255, 256, 257, rng.randrange(1024)))]
                    + [rng.getrandbits(34) for _ in range(width - 1)]
                    for _ in range(rows)
                ]
                source = array("Q", (cell for record in records for cell in record))
                page = array("Q", [POISON]) * (width * STRIDE)
                writer.cb_transpose(source, rows, width, page)

                # Check the layout before consuming it so compensating mistakes
                # in the reader and writer cannot hide a bad transpose.
                for c, values in enumerate(zip(*records)):
                    start = c * STRIDE
                    self.assertEqual(list(page[start:start + rows]), list(values))
                    self.assertEqual(list(page[start + rows:start + STRIDE]), [POISON] * (STRIDE - rows))

                output = array("Q", [POISON]) * 5
                reader.cb_scan(page, rows, output)
                self.assertEqual(list(output), model(records, range(width)))
                for c in (0, rng.randrange(width), width - 1):
                    reader.cb_project(page, rows, c, output)
                    self.assertEqual(list(output), model(records, [c]))

    def test_empty(self):
        page = array("Q")
        writer.cb_transpose([], 0, 0, page)
        output = array("Q", [POISON]) * 5
        reader.cb_scan(page, 0, output)
        self.assertEqual(list(output), model([], []))

    def test_errors_preserve_outputs(self):
        page = array("Q", [POISON]) * STRIDE
        with self.assertRaises(writer.ScanError) as error:
            writer.cb_transpose([1], 2, 1, page)
        self.assertEqual(error.exception.name, "BadPage")
        self.assertEqual(list(page), [POISON] * STRIDE)

        output = array("Q", [42]) * 5
        with self.assertRaises(reader.ScanError) as error:
            reader.cb_project(page, 2, 1, output)
        self.assertEqual(error.exception.name, "BadColumn")
        self.assertEqual(list(output), [42] * 5)
        with self.assertRaises(reader.ScanError) as error:
            reader.cb_scan(page, 2, output)
        self.assertEqual(error.exception.name, "Overflow")
        self.assertEqual(list(output), [42] * 5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reader", type=Path)
    parser.add_argument("writer", type=Path)
    args = parser.parse_args()
    reader = binding("reader", args.reader)
    writer = binding("writer", args.writer)
    unittest.main(argv=[__file__])
