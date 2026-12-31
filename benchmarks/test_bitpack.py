# SPDX-License-Identifier: Apache-2.0
"""Check the native bitpack codec against an independent integer oracle."""

import argparse
from array import array
import json
from pathlib import Path
import random
import unittest

if __package__:
    from .test_pages import binding
else:
    from test_pages import binding

POISON = (1 << 64) - 1
SEED = 0xCB05


def model(values):
    """Return width-tagged low-bit-first words using Python big integers."""
    width = max((value.bit_length() for value in values), default=0)
    payload = 0
    for index, value in enumerate(values):
        payload |= value << (index * width)
    words = [width]
    for shift in range(0, width * len(values), 64):
        words.append((payload >> shift) & POISON)
    return words


def values_for(width, length, rng):
    if width == 0:
        return [0] * length
    values = [rng.getrandbits(width) for _ in range(length)]
    # Ensure this is an exact-width corpus, including the 64-bit boundary.
    values[0] |= 1 << (width - 1)
    return values


def sizes():
    results = {}
    rng = random.Random(SEED)
    for width in (0, 1, 2, 7, 8, 9, 31, 32, 33, 63, 64):
        values = values_for(width, 256, rng)
        encoded = model(values)
        results[str(width)] = {
            "rows": len(values),
            "raw_bytes": len(values) * 8,
            "encoded_words": len(encoded),
            "encoded_bytes": len(encoded) * 8,
        }
    return {"seed": SEED, "distributions": results}


@unittest.skipUnless(__name__ == "__main__", "needs native codec build directory")
class NativeBitpack(unittest.TestCase):
    def test_widths_and_all_lengths(self):
        rng = random.Random(SEED)
        checked_words = 0
        for width in range(65):
            for rows in range(1, 257):
                values = values_for(width, rows, rng)
                expected = model(values)
                with self.subTest(width=width, rows=rows):
                    # Allocate the required maximum and poison the unused suffix.
                    encoded = array("Q", [POISON]) * (rows + 1)
                    used = native.cb_bits_encode(values, encoded)
                    self.assertEqual(used, len(expected))
                    self.assertEqual(list(encoded[:used]), expected)
                    self.assertEqual(list(encoded[used:]), [POISON] * (rows + 1 - used))

                    decoded = array("Q", [POISON]) * rows
                    native.cb_bits_decode(expected, decoded)
                    self.assertEqual(list(decoded), values)
                    checked_words += used
        self.assertGreater(checked_words, 0)

    def test_cross_word_boundaries_and_disjoint_slices(self):
        rng = random.Random(SEED ^ 0xA11A5)
        # These widths place successive values across 64-bit word edges.
        for width in (1, 3, 5, 7, 9, 17, 31, 33, 63, 64):
            for rows in (2, 7, 8, 9, 63, 64, 65, 127, 128, 129, 256):
                values = values_for(width, rows, rng)
                expected = model(values)
                with self.subTest(width=width, rows=rows):
                    encoded = array("Q", [POISON]) * (rows + 1)
                    used = native.cb_bits_encode(values, encoded)
                    self.assertEqual(list(encoded[:used]), expected)
                    output = array("Q", [POISON]) * rows
                    native.cb_bits_decode(encoded[:used], output)
                    self.assertEqual(list(output), values)

    def test_encode_capacity_and_output_suffix(self):
        for rows, slots in ((0, 1), (257, 258), (8, 8)):
            output = array("Q", [42]) * slots
            with self.assertRaises(native.CodecError):
                native.cb_bits_encode([0] * rows, output)
            self.assertEqual(list(output), [42] * slots)
        values = [0, 1, 0x1234, 7]
        expected = model(values)
        output = array("Q", [POISON]) * (len(values) + 1)
        used = native.cb_bits_encode(values, output)
        self.assertEqual(used, len(expected))
        self.assertEqual(list(output[:used]), expected)
        self.assertEqual(list(output[used:]), [POISON] * (len(output) - used))

        # Capacity is checked against input length plus the width header, even
        # when this input's compact representation would use fewer words.
        short = array("Q", [POISON]) * len(values)
        before = list(short)
        with self.assertRaises(native.CodecError):
            native.cb_bits_encode(values, short)
        self.assertEqual(list(short), before)

    def test_malformed_streams_preserve_output(self):
        # width 2 is nonminimal for values all below 2; word counts and unused
        # high padding bits must also match the exact packed shape.
        malformed = (
            ([2, 1], 1),                 # nonminimal width
            ([1], 1),                    # absent packed payload
            ([1, 1, 0], 1),             # extra packed word
            ([1, 0x8000000000000001], 1),  # nonzero unused padding
            ([65, 0], 1),               # width out of range
            ([0, 0], 1),                # width zero has no payload words
            ([], 1),
            ([0], 257),
            ([2, 1], 0),                # invalid requested output length
        )
        for encoded, rows in malformed:
            with self.subTest(encoded=encoded, rows=rows):
                output = array("Q", [POISON]) * rows
                before = list(output)
                with self.assertRaises(native.CodecError):
                    native.cb_bits_decode(encoded, output)
                self.assertEqual(list(output), before)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    native = binding("bitpack", parser.parse_args().directory)
    tests = native_main(argv=[__file__], exit=False)
    if not tests.result.wasSuccessful():
        raise SystemExit(1)
    print(json.dumps(sizes(), indent=2))
