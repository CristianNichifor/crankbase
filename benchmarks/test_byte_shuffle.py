# SPDX-License-Identifier: Apache-2.0
"""Check native byte-plane shuffle and inverse against an independent oracle."""

import argparse
from pathlib import Path
import random
import subprocess
import unittest

MAX_ROWS = 65536


def split_bytes(width, raw):
    if width not in (2, 4, 8) or len(raw) == 0 or len(raw) % width:
        raise ValueError("expected one or more complete 2, 4 or 8 byte rows")
    rows = len(raw) // width
    return b"".join(raw[byte::width] for byte in range(width))


def join_bytes(width, shuffled):
    if width not in (2, 4, 8) or len(shuffled) == 0 or len(shuffled) % width:
        raise ValueError("expected one or more complete 2, 4 or 8 byte planes")
    rows = len(shuffled) // width
    out = bytearray(len(shuffled))
    for byte in range(width):
        plane = shuffled[byte * rows:(byte + 1) * rows]
        for row, value in enumerate(plane):
            out[row * width + byte] = value
    return bytes(out)


def source_bytes(width, rows, seed):
    rng = random.Random(seed)
    return bytes(rng.randrange(256) for _ in range(width * rows))


def execute(command, width, raw):
    request = bytes((ord(command), width)) + raw
    return subprocess.run([tool], input=request, capture_output=True, timeout=30)


@unittest.skipUnless(__name__ == "__main__", "needs native byte_shuffle_tool binary")
class ByteShuffle(unittest.TestCase):
    def check_roundtrip(self, width, raw):
        with self.subTest(command="S", width=width, rows=len(raw) // width):
            shuffled = execute("S", width, raw)
            self.assertEqual(shuffled.returncode, 0, shuffled.stderr[:240])
            self.assertEqual(shuffled.stdout, split_bytes(width, raw))
        with self.subTest(command="U", width=width, rows=len(raw) // width):
            restored = execute("U", width, shuffled.stdout)
            self.assertEqual(restored.returncode, 0, restored.stderr[:240])
            self.assertEqual(restored.stdout, raw)

    def test_widths_and_row_boundaries(self):
        lengths = (1, 2, 3, 7, 8, 9, 255, 256, 257, 1024, 4095, 65535)
        for width in (2, 4, 8):
            for rows in lengths:
                self.check_roundtrip(width, source_bytes(width, rows, 0xCB00 + width * 100000 + rows))

    def test_float_bit_patterns_are_preserved_exactly(self):
        f32 = (
            0x00000000, 0x80000000, 0x3F800000, 0x7F800000,
            0xFF800000, 0x7FC00042, 0x7FA12345, 0x00000001,
        )
        f64 = (
            0x0000000000000000, 0x8000000000000000,
            0x3FF0000000000000, 0x7FF0000000000000,
            0xFFF0000000000000, 0x7FF8000000000042,
            0x7FF0000000000001, 0x0000000000000001,
        )
        for width, words in ((4, f32), (8, f64)):
            raw = b"".join(word.to_bytes(width, "little") for word in words)
            self.check_roundtrip(width, raw)

    def test_invalid_commands_widths_and_shapes(self):
        invalid = (
            b"", b"S", b"X\x02\x00\x01", b"S\x01\x00\x01",
            b"S\x03\x00\x01\x02", b"U\x05\x00\x01\x02\x03\x04",
            b"S\x02", b"U\x04\x00\x01\x02",
            b"S\x02" + bytes(3), b"U\x04" + bytes(7),
        )
        for request in invalid:
            with self.subTest(length=len(request), prefix=request[:2]):
                result = subprocess.run([tool], input=request, capture_output=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")

        for width in (2, 4, 8):
            too_many = bytes(width * (MAX_ROWS + 1))
            with self.subTest(width=width, rows=MAX_ROWS + 1):
                result = subprocess.run([tool], input=b"S" + bytes((width,)) + too_many,
                                        capture_output=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")

    def test_largest_input_is_accepted_for_every_width(self):
        for width in (2, 4, 8):
            raw = source_bytes(width, MAX_ROWS, 0xA110 + width)
            self.check_roundtrip(width, raw)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    compiler, out = args.compiler.resolve(), args.out.resolve()
    tool = out / "byte_shuffle_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
