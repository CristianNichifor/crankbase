# SPDX-License-Identifier: Apache-2.0
"""Check the isolated tail codec against logical rows and report payload sizes."""

import argparse
from array import array
import json
from pathlib import Path
import unittest

if __package__:
    from .test_pages import POISON, STRIDE, binding
else:
    from test_pages import POISON, STRIDE, binding

ROWS = (1, 2, 255, 256, 257, 511, 512)
WIDTHS = (1, 2, 1500)


def model(first, live, width):
    """Transpose rows into both reference layouts independently of the codec."""
    rows = [
        [(r << 32) | c for c in range(width)]
        for r in range(first, first + live)
    ]
    rows[-1][-1] = POISON  # A maximal live u64 is data, never a sentinel.
    compact = array("Q")
    page = array("Q")
    padding = array("Q", [0]) * (STRIDE - live)
    for column in zip(*rows, strict=True):
        compact.extend(column)
        page.extend(column)
        page.extend(padding)
    return page, compact


def sizes():
    for rows in ROWS:
        pages = (rows + STRIDE - 1) // STRIDE
        for width in WIDTHS:
            padded = pages * STRIDE * width * 8
            compact = rows * width * 8
            yield {"rows": rows, "columns": width, "pages": pages,
                   "padded_bytes": padded, "compact_bytes": compact,
                   "saved_bytes": padded - compact}


@unittest.skipUnless(__name__ == "__main__", "needs native tail build directory")
class NativeTail(unittest.TestCase):
    def test_segment_matrix(self):
        for case in sizes():
            rows, width = case["rows"], case["columns"]
            decoded = array("Q", [42]) * (width * STRIDE)
            used = 0
            for first in range(0, rows, STRIDE):
                live = min(STRIDE, rows - first)
                with self.subTest(rows=rows, width=width, first=first):
                    page, compact = model(first, live, width)
                    packed = array("Q", [42]) * (width * live)
                    self.assertEqual(native.cb_tail_pack(memoryview(page), live, packed), 0)
                    self.assertTrue(packed.tobytes() == compact.tobytes(), "wrong packed bytes")
                    used += len(packed) * packed.itemsize
                    # Decode the model bytes, reusing the previous page's
                    # destination to expose any stale lanes on a short tail.
                    self.assertEqual(native.cb_tail_unpack(memoryview(compact), live, decoded), 0)
                    self.assertTrue(decoded.tobytes() == page.tobytes(), "wrong PAX bytes")
            self.assertEqual(used, case["compact_bytes"])

    def test_padding_rejection_preserves_output(self):
        for live, width in ((1, 1), (2, 2), (255, 1500)):
            page, compact = model(0, live, width)
            for index in (live, len(page) - 1):
                with self.subTest(live=live, width=width, index=index):
                    page[index] = POISON
                    output = array("Q", [42]) * len(compact)
                    before = output.tobytes()
                    self.assertEqual(native.cb_tail_pack(memoryview(page), live, output), 1)
                    self.assertTrue(output.tobytes() == before, "pack changed output on error")
                    page[index] = 0

    def test_dimensions_preserve_output(self):
        # Page words, live rows and compact words. Include both short and
        # trailing slices, even when each buffer alone has a valid width.
        for padded, live, packed in (
            (0, 0, 0), (0, 1, 0), (256, 0, 0), (256, 257, 257),
            (1501 * STRIDE, 1, 1501), (511, 2, 4), (513, 2, 4),
            (512, 2, 3), (512, 2, 5), (512, 2, 2), (512, 2, 6),
            (256, 256, 255), (256, 256, 257),
        ):
            for operation, source, target in (
                (native.cb_tail_pack, padded, packed),
                (native.cb_tail_unpack, packed, padded),
            ):
                with self.subTest(op=operation.__name__, padded=padded, live=live, packed=packed):
                    data = array("Q", [0]) * source
                    output = array("Q", [42]) * target
                    before = output.tobytes()
                    self.assertEqual(operation(memoryview(data), live, output), 1)
                    self.assertTrue(output.tobytes() == before, "changed output on error")


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    native = binding("tail", parser.parse_args().directory)
    tests = native_main(argv=[__file__], exit=False)
    if not tests.result.wasSuccessful():
        raise SystemExit(1)
    print(json.dumps({"payloads": list(sizes())}, indent=2))
