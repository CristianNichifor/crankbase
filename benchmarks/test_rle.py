# SPDX-License-Identifier: Apache-2.0
"""Check the native column codec and print exact encoded sizes as JSON."""

import argparse
from array import array
from itertools import groupby
import json
from pathlib import Path
import random
import unittest

if __package__:
    from .test_pages import POISON, STRIDE, binding
else:
    from test_pages import POISON, STRIDE, binding

SEED = 0xCB04


def corpus():
    rng = random.Random(SEED)
    mixed = []
    while len(mixed) < STRIDE:
        mixed.extend([rng.getrandbits(64)] * rng.randint(1, 13))
    return {
        "constant": [POISON] * STRIDE,
        "runs_8": [i // 8 for i in range(STRIDE)],
        "runs_2": [i // 2 for i in range(STRIDE)],
        "alternating": [i % 2 for i in range(STRIDE)],
        "random_u64": [rng.getrandbits(64) for _ in range(STRIDE)],
        "mixed": mixed[:STRIDE],
    }


def model(values):
    runs = [(len(list(group)), value) for value, group in groupby(values)]
    plain = [1, *values]
    compressed = [2, *(word for run in runs for word in run)]
    return min(plain, compressed, key=len), len(runs)


def sizes():
    results = {}
    for name, values in corpus().items():
        encoded = array("Q", [0]) * (len(values) + 1)
        used = native.cb_encode(values, encoded)
        _, runs = model(values)
        results[name] = {
            "runs": runs,
            "encoding": {1: "plain", 2: "rle"}[encoded[0]],
            "raw_bytes": len(values) * 8,
            "tagged_plain_bytes": (len(values) + 1) * 8,
            "encoded_bytes": used * 8,
        }
    return {"seed": SEED, "rows": STRIDE, "distributions": results}


@unittest.skipUnless(__name__ == "__main__", "needs native codec build directory")
class NativeCodec(unittest.TestCase):
    def test_all_prefixes(self):
        for name, column in corpus().items():
            for rows in range(1, STRIDE + 1):
                with self.subTest(distribution=name, rows=rows):
                    values = column[:rows]
                    expected, _ = model(values)
                    encoded = array("Q", [42]) * (rows + 1)
                    used = native.cb_encode(values, encoded)
                    self.assertEqual(used, len(expected))
                    self.assertEqual(list(encoded[:used]), expected)
                    self.assertEqual(list(encoded[used:]), [42] * (rows + 1 - used))
                    decoded = array("Q", [42]) * rows
                    native.cb_decode(expected, decoded)
                    self.assertEqual(list(decoded), values)

    def test_plain_is_always_decodable(self):
        decoded = array("Q", [42]) * STRIDE
        native.cb_decode([1] + [POISON] * STRIDE, decoded)
        self.assertEqual(list(decoded), [POISON] * STRIDE)

    def test_repeated_values_with_separate_runs(self):
        values = [0, 0, 0, POISON, 0, 0, 0]
        output = array("Q", [42]) * 8
        used = native.cb_encode(values, output)
        self.assertEqual(used, 7)
        self.assertEqual(list(output[:used]), [2, 3, 0, 1, POISON, 3, 0])
        decoded = array("Q", [42]) * 7
        native.cb_decode(output[:used], decoded)
        self.assertEqual(list(decoded), values)

    def test_encode_capacity(self):
        output = array("Q", [42]) * (STRIDE + 1)
        used = native.cb_encode([1, 1, 1], output)
        self.assertEqual(used, 3)
        self.assertEqual(list(output), [2, 3, 1] + [42] * (STRIDE - 2))
        for rows, slots, name in ((0, 1, "BadRows"), (257, 258, "BadRows"), (8, 8, "BadOutput")):
            with self.subTest(rows=rows, slots=slots):
                output = array("Q", [42]) * slots
                with self.assertRaises(native.CodecError) as error:
                    native.cb_encode([1] * rows, output)
                self.assertEqual(error.exception.name, name)
                self.assertEqual(list(output), [42] * slots)

    def test_malformed_streams_preserve_output(self):
        for encoded, rows, name in (
            ([1], 0, "BadRows"),
            ([2, 257, 7], 257, "BadRows"),
            ([], 1, "BadShape"),
            ([0, 1], 1, "BadTag"),
            ([POISON, 1], 1, "BadTag"),
            ([1, 7], 2, "BadShape"),
            ([1, 7, 8], 1, "BadShape"),
            ([2], 8, "BadShape"),
            ([2, 4, 7, 4], 8, "BadShape"),
            ([2, 2, 7, 2, 8], 4, "BadShape"),
            ([2, 1, 7, 2, 8], 3, "BadShape"),
            ([2, 4, 7, 4, 7], 8, "BadRun"),
            ([2, 8, 7, 0, 8], 8, "BadRun"),
            ([2, 4, 7, 3, 8], 8, "BadRun"),
            ([2, 4, 7, 5, 8], 8, "BadRun"),
            ([2, 4, 7, POISON, 8], 8, "BadRun"),
            ([2, (1 << 32) + 8, 7], 8, "BadRun"),
        ):
            with self.subTest(encoded=encoded, rows=rows):
                output = array("Q", [42]) * rows
                with self.assertRaises(native.CodecError) as error:
                    native.cb_decode(encoded, output)
                self.assertEqual(error.exception.name, name)
                self.assertEqual(list(output), [42] * rows)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    native = binding("rle", parser.parse_args().directory)
    tests = native_main(argv=[__file__], exit=False)
    if not tests.result.wasSuccessful():
        raise SystemExit(1)
    print(json.dumps(sizes(), indent=2))
