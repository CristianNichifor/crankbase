# SPDX-License-Identifier: Apache-2.0
"""Exercise the native reader and page builder via their generated bindings.

Run python3 benchmarks/test_pages.py READER_DIR WRITER_DIR after linking
each freestanding module.o as module.so beside its module_ctypes.py.
"""

import argparse
from array import array
from ctypes import c_uint64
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

    def test_filtered_reused_page(self):
        rng = random.Random(0xCB02)
        # A ctypes array passes through the native binding without a copy.
        page = (c_uint64 * (3 * STRIDE))()
        page[:] = [POISON] * len(page)
        # Reuse the same backing store. Short tails retain poison or old keys
        # on the opposite side of the threshold from the current page.
        key_sets = [
            [255] * 7,
            [rng.randrange(256) for _ in range(STRIDE)],
            [256] * 255,
            [255, 256] + [rng.randrange(512) for _ in range(15)],
            [256],
            [0],
        ]
        for keys in key_sets:
            records = [
                (key, rng.getrandbits(44), POISON if key >= 256 else rng.getrandbits(52))
                for key in keys
            ]
            rows = len(records)
            source = array("Q", (cell for record in records for cell in record))
            writer.cb_transpose(source, rows, 3, page)
            snapshot = bytes(page)
            matches = [record for record in records if record[0] < 256]
            mixed = 0 < len(matches) < rows
            for column in range(3):
                total = sum(record[column] for record in matches)
                for zones in (False, True):
                    with self.subTest(rows=rows, selected=len(matches), column=column, zones=zones):
                        output = array("Q", [POISON]) * 4
                        reader.cb_filtered(page, rows, column, zones, output)
                        # Zone verification visits every key. Only mixed pages
                        # require a second pass. Reads count roles even for key projection.
                        key_reads = 2 * rows if zones and mixed else rows
                        expected = [len(matches), total, key_reads, len(matches)]
                        self.assertEqual(list(output), expected)
                        self.assertEqual(bytes(page), snapshot)

    def test_filtered_overflow(self):
        page = array("Q", [POISON]) * (2 * STRIDE)
        for last_key in (255, 256):
            writer.cb_transpose([0, POISON, 1, 1, last_key, 0], 3, 2, page)
            for zones in (False, True):
                with self.subTest(last_key=last_key, zones=zones):
                    output = array("Q", [42]) * 4
                    with self.assertRaises(reader.ScanError) as error:
                        reader.cb_filtered(page, 3, 1, zones, output)
                    self.assertEqual(error.exception.name, "Overflow")
                    self.assertEqual(list(output), [42] * 4)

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
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reader", type=Path)
    parser.add_argument("writer", type=Path)
    args = parser.parse_args()
    reader = binding("reader", args.reader)
    writer = binding("writer", args.writer)
    native_main(argv=[__file__])
