# SPDX-License-Identifier: Apache-2.0
"""Check the native byte-string dictionary codec against a bit-level oracle."""

import argparse
from pathlib import Path
import struct
import subprocess
import unittest

def source(values):
    rows = len(values)
    nulls = bytearray((rows + 7) // 8)
    offsets = [0]
    data = bytearray()
    for row, value in enumerate(values):
        if value is None:
            nulls[row // 8] |= 1 << (row % 8)
        else:
            data.extend(value)
        offsets.append(len(data))
    return (struct.pack("<Q", rows) + bytes(nulls) +
            struct.pack(f"<{rows + 1}H", *offsets) + bytes(data))


def encode(values):
    rows = len(values)
    dictionary = []
    positions = {}
    codes = []
    for value in values:
        if value is None:
            codes.append(0)
            continue
        if value not in positions:
            positions[value] = len(dictionary)
            dictionary.append(value)
        codes.append(positions[value])

    offsets = [0]
    body = bytearray()
    for value in dictionary:
        body.extend(value)
        offsets.append(len(body))
    width = max(len(dictionary) - 1, 0).bit_length()
    packed = bytearray((rows * width + 7) // 8)
    for row, code in enumerate(codes):
        for bit in range(width):
            packed_bit = row * width + bit
            packed[packed_bit // 8] |= ((code >> bit) & 1) << (packed_bit % 8)
    return (struct.pack("<H", len(dictionary)) +
            struct.pack(f"<{len(offsets)}H", *offsets) + bytes(body) + bytes(packed))


def q_request(values, encoded, needle):
    rows = len(values)
    source_bytes = source(values)
    null_bytes = (rows + 7) // 8
    nulls = source_bytes[8:8 + null_bytes]
    return (b"Q" + struct.pack("<Q", rows) + nulls + struct.pack("<Q", len(needle)) +
            needle + encoded)


def expected_mask(values, needle):
    matches = [row for row, value in enumerate(values) if value is not None and value == needle]
    words = [0, 0, 0, 0]
    for row in matches:
        words[row // 64] |= 1 << (row % 64)
    return struct.pack("<Q4Q", len(matches), *words)


def decode_request(values, encoded):
    rows = len(values)
    source_bytes = source(values)
    null_bytes = (rows + 7) // 8
    nulls = source_bytes[8:8 + null_bytes]
    return b"D" + struct.pack("<Q", rows) + nulls + encoded


def decode_expected(values):
    data = bytearray()
    offsets = [0]
    for value in values:
        if value is not None:
            data.extend(value)
        offsets.append(len(data))
    return struct.pack(f"<{len(offsets)}H", *offsets) + bytes(data)


@unittest.skipUnless(__name__ == "__main__", "needs native string dictionary executable")
class StringDictionary(unittest.TestCase):
    def run_cli(self, request, expected=None):
        result = subprocess.run([str(binary)], input=request, capture_output=True, timeout=30)
        if expected is None:
            self.assertNotEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, b"")
        else:
            self.assertEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, expected)
        return result

    def check_column(self, values, needles):
        encoded = encode(values)
        self.run_cli(b"E" + source(values), encoded)
        for needle in needles:
            self.run_cli(q_request(values, encoded, needle), expected_mask(values, needle))
        self.run_cli(decode_request(values, encoded), decode_expected(values))

    def test_unicode_binary_empty_nulls_and_first_use_order(self):
        values = [b"zeta", "π".encode(), None, b"", b"zeta", b"\x00\xff",
                  "π".encode(), None, b"tail"]
        self.check_column(values, [b"zeta", "π".encode(), b"", b"\x00\xff", b"missing"])

    def test_256_distinct_codes_and_all_null_dictionary(self):
        # Every byte is distinct; width reaches eight bits and all four
        # equality-mask words are independently exercised.
        values = [bytes((value,)) for value in range(256)]
        self.check_column(values, [bytes((value,)) for value in (0, 63, 64, 127, 128, 255)] + [b"absent"])
        self.check_column([None] * 256, [b"", b"x"])

    def test_single_value_and_nulls_share_zero_code_safely(self):
        values = [None, b"same", b"same", None, b"same", b"same", None]
        self.check_column(values, [b"same", b"other"])

    def test_rejects_malformed_sources_and_encoded_streams(self):
        values = [b"a", None, b"b"]
        raw = source(values)
        rows = len(values)
        null_bytes = (rows + 7) // 8
        offset_at = 8 + null_bytes
        invalid_offsets = bytearray(raw)
        struct.pack_into("<H", invalid_offsets, offset_at + 2, 0)
        bad_padding = bytearray(raw)
        bad_padding[8] |= 0x80
        for bad in (b"E" + struct.pack("<Q", 0), b"E" + struct.pack("<Q", 257),
                    b"E" + bytes(invalid_offsets), b"E" + bytes(bad_padding), b"E" + raw + b"x"):
            self.run_cli(bad)

        # D=3, offsets (0,1,2,3), distinct bytes, then 2-bit codes for rows.
        # First code 1 violates first-use order; code 3 is out of dictionary;
        # setting unused high bits violates canonical padding.
        def malformed(encoded):
            return (b"D" + struct.pack("<Q", rows) + bytes(1) + encoded)

        noncanonical_order = struct.pack("<5H", 3, 0, 1, 2, 3) + b"abc" + bytes((0b00000101,))
        out_of_range = struct.pack("<5H", 3, 0, 1, 2, 3) + b"abc" + bytes((0b00001100,))
        bad_padding_bits = struct.pack("<4H", 2, 0, 1, 2) + b"ab" + bytes((0b11111010,))
        bad_dictionary_offsets = struct.pack("<4H", 2, 0, 2, 1) + b"ab" + bytes((0,))
        duplicate_values = struct.pack("<4H", 2, 0, 1, 2) + b"aa" + bytes((0b00000100,))
        for encoded in (noncanonical_order, out_of_range, bad_padding_bits,
                        bad_dictionary_offsets, duplicate_values, b"\xff\xff"):
            self.run_cli(malformed(encoded))

        encoded = encode(values)
        needle_size = 1 << 20
        self.run_cli(b"Q" + struct.pack("<Q", rows) + bytes(1) +
                     struct.pack("<Q", needle_size) + b"short" + encoded)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.output))
    binary = out / "string_dictionary_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
