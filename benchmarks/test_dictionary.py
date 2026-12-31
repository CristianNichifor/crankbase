# SPDX-License-Identifier: Apache-2.0
"""Check the native dictionary column codec and print exact encoded sizes as JSON."""

import argparse
from array import array
import json
from pathlib import Path
import random
import unittest

if __package__:
    from .test_pages import POISON, STRIDE, binding
else:
    from test_pages import POISON, STRIDE, binding

SEED = 0xCB05


def model(values):
    """Return the specified canonical representation."""
    dictionary = []
    positions = {}
    indices = []
    for value in values:
        if value not in positions:
            positions[value] = len(dictionary)
            dictionary.append(value)
        indices.append(positions[value])
    packed_words = (len(values) + 7) // 8
    if len(dictionary) + packed_words < len(values):
        packed = [0] * packed_words
        for row, index in enumerate(indices):
            packed[row // 8] |= index << ((row % 8) * 8)
        return [len(dictionary), *dictionary, *packed]
    return [0, *values]


def corpus():
    rng = random.Random(SEED)
    return {
        "constant": [POISON] * STRIDE,
        "two_values": [i % 2 for i in range(STRIDE)],
        "four_values": [i % 4 for i in range(STRIDE)],
        "first_appearance": [v for v in (9, 3, 5, 9, 3, 5)] * 42 + [9, 3, 5, 9],
        "random_u64": [rng.getrandbits(64) for _ in range(STRIDE)],
    }


def sizes():
    results = {}
    for name, values in corpus().items():
        encoded = array("Q", [0]) * (len(values) + 1)
        used = native.cb_dict_encode(values, encoded)
        expected = model(values)
        results[name] = {
            "unique": len(set(values)),
            "encoding": "dictionary" if expected[0] else "plain",
            "raw_bytes": len(values) * 8,
            "tagged_plain_bytes": (len(values) + 1) * 8,
            "encoded_bytes": used * 8,
        }
    return {"seed": SEED, "rows": STRIDE, "distributions": results}


@unittest.skipUnless(__name__ == "__main__", "needs native codec build directory")
class NativeDictionary(unittest.TestCase):
    def test_all_prefixes_against_independent_oracle(self):
        for name, column in corpus().items():
            for rows in range(1, STRIDE + 1):
                values = column[:rows]
                expected = model(values)
                with self.subTest(distribution=name, rows=rows):
                    encoded = array("Q", [42]) * (rows + 1)
                    used = native.cb_dict_encode(values, encoded)
                    self.assertEqual(used, len(expected))
                    self.assertEqual(list(encoded[:used]), expected)
                    self.assertEqual(list(encoded[used:]), [42] * (rows + 1 - used))
                    decoded = array("Q", [42]) * rows
                    native.cb_dict_decode(encoded[:used], decoded)
                    self.assertEqual(list(decoded), values)

    def test_crossover_boundaries(self):
        # Dictionary size k is selected exactly when k + ceil(rows/8) < rows.
        for rows in range(1, STRIDE + 1):
            packed_words = (rows + 7) // 8
            boundary = rows - packed_words
            for unique in {max(1, boundary - 1), max(1, boundary), max(1, boundary + 1)}:
                if unique > rows:
                    continue
                values = [i % unique for i in range(rows)]
                expected = model(values)
                with self.subTest(rows=rows, unique=unique):
                    output = array("Q", [91]) * (rows + 1)
                    used = native.cb_dict_encode(values, output)
                    self.assertEqual(list(output[:used]), expected)
                    self.assertEqual(used, len(expected))

    def test_plain_is_decodable_even_when_compressible(self):
        values = [POISON] * 256
        output = array("Q", [42]) * len(values)
        native.cb_dict_decode([0, *values], output)
        self.assertEqual(list(output), values)

    def test_dictionary_order_and_packing(self):
        values = [POISON, 7, POISON, 8, 7, 8, 8, POISON, 7]
        expected = [3, POISON, 7, 8, 0x0002020102000100, 0x1]
        output = array("Q", [42]) * (len(values) + 1)
        used = native.cb_dict_encode(values, output)
        self.assertEqual(list(output[:used]), expected)
        decoded = array("Q", [42]) * len(values)
        native.cb_dict_decode(expected, decoded)
        self.assertEqual(list(decoded), values)

    def test_encode_capacity_and_row_limits(self):
        output = array("Q", [42]) * (STRIDE + 1)
        used = native.cb_dict_encode([7] * 8, output)
        self.assertEqual(used, len(model([7] * 8)))
        self.assertEqual(list(output[used:]), [42] * (STRIDE + 1 - used))
        for rows, slots in ((0, 1), (257, 258), (8, 8)):
            with self.subTest(rows=rows, slots=slots):
                output = array("Q", [42]) * slots
                with self.assertRaises(native.CodecError):
                    native.cb_dict_encode([7] * rows, output)
                self.assertEqual(list(output), [42] * slots)

    def test_malformed_streams_preserve_output(self):
        # Each stream violates one canonical or structural requirement.
        malformed = [
            ([0], 0),
            ([0] * 258, 257),
            ([], 1),                         # no tag
            ([0], 1),                        # short plain stream
            ([0, 1, 2], 1),                  # long plain stream
            ([POISON, 1], 1),                # unknown tag
            ([1], 1),                        # missing dictionary and indices
            ([2, 4, 5], 8),                  # missing packed indices
            ([2, 4, 5, 256], 3),               # dictionary does not save space
            ([2, 4, 4, 256], 8),              # duplicate dictionary entries
            ([2, 5, 4, 0x01010101], 8),      # wrong first-appearance order
            ([2, 4, 5, 0x00000002], 8),      # index outside dictionary
            ([2, 4, 5, 0, 0x101], 9),  # nonzero high padding
            ([3, 4, 5, 6, 0], 8),            # unused dictionary entries
            ([1, 4, 0], 2),                  # non-saving one-value dictionary
        ]
        for encoded, rows in malformed:
            with self.subTest(encoded=encoded, rows=rows):
                output = array("Q", [42]) * rows
                with self.assertRaises(native.CodecError):
                    native.cb_dict_decode(encoded, output)
                self.assertEqual(list(output), [42] * rows)

    def test_disjoint_slices(self):
        values = [4, 9, 4, 9] * 8
        source = array("Q", values + [42] * (len(values) + 1))
        input_view = memoryview(source)[:len(values)]
        output_view = memoryview(source)[len(values):]
        expected = model(values)
        used = native.cb_dict_encode(input_view, output_view)
        self.assertEqual(list(output_view[:used]), expected)
        decoded_backing = array("Q", [42]) * (len(values) + 1)
        decode_input = memoryview(source)[len(values):len(values) + used]
        decode_output = memoryview(decoded_backing)[:len(values)]
        native.cb_dict_decode(decode_input, decode_output)
        self.assertEqual(list(decode_output), values)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    native = binding("dictionary", parser.parse_args().directory)
    tests = native_main(argv=[__file__], exit=False)
    if not tests.result.wasSuccessful():
        raise SystemExit(1)
    print(json.dumps(sizes(), indent=2))
