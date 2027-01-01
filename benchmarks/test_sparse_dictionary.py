# SPDX-License-Identifier: Apache-2.0
"""Independent byte oracle for partial sparse string dictionaries."""

import argparse
from pathlib import Path
import struct
import subprocess
import unittest

MAX_ROWS = 256
MAX_VALUE_BYTES = 128
MAX_DATA_BYTES = 32768


def _shape(values):
    if not 1 <= len(values) <= MAX_ROWS:
        raise ValueError("row count outside 1..256")
    for value in values:
        if value is not None and (not isinstance(value, bytes) or len(value) > MAX_VALUE_BYTES):
            raise ValueError("values must be byte strings of at most 128 bytes or None")
    if sum(len(value) for value in values if value is not None) > MAX_DATA_BYTES:
        raise ValueError("present data exceeds 32768 bytes")


def source(values):
    """Return the driver's raw input: null bitmap, u16 offsets, and bytes."""
    _shape(values)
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
    return (bytes(nulls) + struct.pack(f"<{rows + 1}H", *offsets) + bytes(data))


def encode(values):
    """Encode values as the canonical sparse dictionary payload (no row prefix)."""
    _shape(values)
    rows = len(values)
    present = [value for value in values if value is not None]
    null_count = rows - len(present)
    null_mode = 1 if not present else 2 if null_count else 0
    nulls = bytearray((rows + 7) // 8)
    if null_mode == 2:
        for row, value in enumerate(values):
            if value is None:
                nulls[row // 8] |= 1 << (row % 8)

    first_row = {}
    counts = {}
    for row, value in enumerate(values):
        if value is not None:
            first_row.setdefault(value, row)
            counts[value] = counts.get(value, 0) + 1
    savings = {value: (count - 1) * len(value) - 1
               for value, count in counts.items()}
    candidates = sorted((value for value in counts if savings[value] > 0),
                        key=lambda value: (-savings[value], first_row[value]))[:32]
    use_dictionary = sum(savings[value] for value in candidates) > 1
    dictionary = sorted(candidates, key=first_row.__getitem__) if use_dictionary else []
    dictionary_ids = {value: index for index, value in enumerate(dictionary)}

    output = bytearray([null_mode | (0x80 if use_dictionary else 0)])
    if null_mode == 2:
        output.extend(nulls)
    if use_dictionary:
        output.append(len(dictionary))
        for value in dictionary:
            output.append(len(value))
            output.extend(value)

    literals = bytearray()
    for value in present:
        if use_dictionary and value in dictionary_ids:
            output.append(129 + dictionary_ids[value])
        else:
            output.append(len(value))
            literals.extend(value)
    output.extend(literals)
    return bytes(output)


def decode_expected(values):
    """The raw source bytes are also the exact expected D response."""
    return source(values)


def request(command, values_or_rows, payload):
    rows = values_or_rows if type(values_or_rows) is int else len(values_or_rows)
    if not 1 <= rows <= MAX_ROWS:
        raise ValueError("row count outside 1..256")
    return command + struct.pack("<H", rows) + payload


@unittest.skipUnless(__name__ == "__main__", "needs native sparse dictionary tool")
class SparseDictionary(unittest.TestCase):
    def run_tool(self, payload, expected=None):
        result = subprocess.run([str(binary)], input=payload, capture_output=True, timeout=30)
        if expected is None:
            self.assertNotEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, b"")
        else:
            self.assertEqual(result.returncode, 0, result.stderr[:240])
            self.assertEqual(result.stdout, expected)
        return result.stdout

    def check(self, values):
        expected = encode(values)
        self.run_tool(request(b"E", values, source(values)), expected)
        self.run_tool(request(b"D", values, expected), decode_expected(values))
        return expected

    def test_partial_dictionary_selection_order_and_all_nulls(self):
        # The second value has much greater savings and wins ranking, but the
        # selected dictionary is serialized in first-use order.
        values = [b"low", b"repeated-value" * 2, b"low", b"repeated-value" * 2,
                  b"repeated-value" * 2, None, b"plain", b"plain", b"repeated-value" * 2]
        encoded = self.check(values)
        self.assertEqual(encoded[0] & 0x7F, 2)
        self.assertTrue(encoded[0] & 0x80)
        count_at = 1 + (len(values) + 7) // 8
        self.assertEqual(encoded[count_at], 3)
        first_entry = count_at + 1
        self.assertEqual(encoded[first_entry:first_entry + 1 + len(b"low")],
                         bytes([3]) + b"low")
        self.check([None] * 256)
        self.assertEqual(encode([None] * 256), b"\x01")

    def test_thresholds_empty_values_limits_and_dictionary_cap(self):
        # A one-byte pair has zero net dictionary saving; savings of exactly
        # one still do not pay for the shared dictionary header.
        for values in ([b"x", b"x"], [b"xy", b"xy"], [b"", b"", b"a"]):
            encoded = self.check(values)
            self.assertFalse(encoded[0] & 0x80)
        self.check([b"", b"", b"", None, b"x"])
        self.check([bytes([i]) * 128 for i in range(256)])

        # Thirty-three eligible values exceed the cap. The 32 highest savings
        # are selected and serialized in their original first-use order.
        values = []
        for index in range(33):
            value = bytes([65 + index % 26]) * (index + 2)
            values.extend([value] * 4)
        encoded = self.check(values)
        self.assertTrue(encoded[0] & 0x80)
        self.assertEqual(encoded[1], 32)

    def test_seeded_mixed_columns_against_byte_oracle(self):
        import random

        for seed in (1, 0x5EED, 20270101):
            rng = random.Random(seed)
            vocabulary = [bytes([i]) + bytes(rng.randrange(0, 9)) for i in range(25)]
            values = [None if rng.randrange(5) == 0 else rng.choice(vocabulary) for _ in range(256)]
            with self.subTest(seed=seed):
                self.check(values)

    def test_noncanonical_and_malformed_requests_are_rejected(self):
        values = [b"abc", b"abc", b"longer-value", b"longer-value", b"longer-value", None]
        canonical = encode(values)
        cases = []
        cases.append(canonical[:-1])
        cases.append(canonical + b"x")
        cases.append(bytes([canonical[0] ^ 0x80]) + canonical[1:])
        cases.append(bytes([canonical[0] | 0x40]) + canonical[1:])
        count_at = 1 + (len(values) + 7) // 8
        cases.append(canonical[:count_at] + b"\x00" + canonical[count_at + 1:])

        # A dictionary with an unreferenced second entry is structurally
        # readable but cannot be the canonical encoder result.
        noncanonical_values = [b"abc", b"abc", b"longer-value", b"longer-value",
                               b"longer-value", b"unused", None]
        valid = encode(noncanonical_values)
        if valid[0] & 0x80:
            # Insert an extra entry after the dictionary's count and entries,
            # then raise the count while leaving row tags untouched.
            dictionary_at = 1 + ((len(noncanonical_values) + 7) // 8
                                if (valid[0] & 0x7F) == 2 else 0)
            old_count = valid[dictionary_at]
            entry_end = dictionary_at + 1
            for _ in range(old_count):
                entry_end += 1 + valid[entry_end]
            extra = b"\x06unused"
            bad = bytearray(valid)
            bad[dictionary_at] = old_count + 1
            bad[entry_end:entry_end] = extra
            cases.append(bytes(bad))

        for index, bad in enumerate(cases):
            with self.subTest(case=index):
                self.run_tool(request(b"D", len(values), bad))

        raw = source([b"a", None, b"b"])
        rows = 3
        bad_bitmap = bytearray(raw)
        bad_bitmap[0] |= 0x80
        bad_offsets = bytearray(raw)
        struct.pack_into("<H", bad_offsets, 4, 2)
        for body in (bytes(bad_bitmap), bytes(bad_offsets), raw[:-1], raw + b"x"):
            self.run_tool(request(b"E", rows, body))
        for bad in (b"", canonical, b"\x03", b"\x82\x80"):
            self.run_tool(request(b"D", rows, bad))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.out))
    binary = out / "sparse_dictionary_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
