# SPDX-License-Identifier: Apache-2.0
"""Independent byte oracle for monotone u64 delta packing and range masks."""

import argparse
from pathlib import Path
import random
import struct
import subprocess
import unittest

MASK = (1 << 64) - 1
SEED = 14695981039346656037
PRIME = 1099511628211


def mix(state, word):
    return ((state ^ word) * PRIME) & MASK


def checksum(words):
    state = SEED
    for word in words:
        state = mix(state, word)
    return state


def width(value):
    return value.bit_length()


def pack_deltas(values):
    if not 1 <= len(values) <= 256:
        raise ValueError("row count outside 1..256")
    if any(type(value) is not int or not 0 <= value <= MASK for value in values):
        raise ValueError("value outside u64")
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    if any(delta < 0 for delta in deltas):
        raise ValueError("values must be monotone")
    bit_width = max((width(delta) for delta in deltas), default=0)
    words_count = (len(deltas) * bit_width + 63) // 64
    packed = 0
    for i, delta in enumerate(deltas):
        packed |= delta << (i * bit_width)
    words = [(packed >> (64 * i)) & MASK for i in range(words_count)]
    prefix = [len(values) << 8 | bit_width, values[0], *words]
    return struct.pack(f"<{len(prefix) + 1}Q", *prefix, checksum(prefix))


def unpack_words(encoded):
    if len(encoded) % 8:
        raise ValueError("encoded byte length is not word aligned")
    return list(struct.unpack(f"<{len(encoded) // 8}Q", encoded))


def expected_values(values):
    return b"".join(struct.pack("<Q", value) for value in values)


def expected_range(values, lower, upper):
    mask = [0, 0, 0, 0]
    count = 0
    if lower <= upper:
        for row, value in enumerate(values):
            if lower <= value <= upper:
                mask[row // 64] |= 1 << (row % 64)
                count += 1
    return struct.pack("<5Q", count, *mask)


def width_vector(bit_width):
    if bit_width == 0:
        return [17] * 256
    if bit_width == 64:
        return [0, MASK]
    delta = 1 << (bit_width - 1)
    base = MASK - 2 * delta
    return [base, base + delta, base + 2 * delta]


def rewrite_checksum(encoded, *, header=None, words=None):
    data = unpack_words(encoded)
    if header is not None:
        data[0] = header
    if words is not None:
        data[2:-1] = words
    data[-1] = checksum(data[:-1])
    return struct.pack(f"<{len(data)}Q", *data)


@unittest.skipUnless(__name__ == "__main__", "needs native delta_tool")
class DeltaPack(unittest.TestCase):
    def run_tool(self, payload, expected_status=0):
        result = subprocess.run([delta_tool], input=payload, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, expected_status, result.stderr[:240])
        if expected_status:
            self.assertEqual(result.stdout, b"")
        return result.stdout

    def encode(self, values):
        encoded = self.run_tool(b"E" + expected_values(values))
        self.assertEqual(encoded, pack_deltas(values))
        return encoded

    def decode(self, encoded, values, expected_status=0):
        raw = self.run_tool(b"D" + encoded, expected_status)
        if expected_status == 0:
            self.assertEqual(raw, expected_values(values))
        return raw

    def query(self, encoded, values, lower, upper, expected_status=0):
        request = b"Q" + struct.pack("<2Q", lower, upper) + encoded
        result = self.run_tool(request, expected_status)
        if expected_status == 0:
            self.assertEqual(result, expected_range(values, lower, upper))
        return result

    def test_exact_width_zero_through_64_and_decode_query(self):
        for bit_width in range(65):
            with self.subTest(width=bit_width):
                values = width_vector(bit_width)
                encoded = self.encode(values)
                self.decode(encoded, values)
                for lower, upper in ((0, MASK), (values[0], values[-1]),
                                     (values[0], values[0]), (values[-1], values[-1]),
                                     (MASK, 0)):
                    self.query(encoded, values, lower, upper)
                words = unpack_words(encoded)
                self.assertEqual(words[0] & 255, bit_width)
                self.assertEqual(words[0] >> 8, len(values))

    def test_row_and_word_boundaries_preserve_lsb_first_masks(self):
        for rows in (1, 2, 63, 64, 65, 127, 128, 129, 191, 192, 255, 256):
            with self.subTest(rows=rows):
                values = [0, *[((i + 1) // 2) for i in range(1, rows)]] if rows else []
                encoded = self.encode(values)
                self.decode(encoded, values)
                for lower, upper in ((0, 0), (1, 32), (31, 64), (MASK, MASK), (8, 7)):
                    self.query(encoded, values, lower, upper)

    def test_singleton_and_equal_maximum_values_keep_zero_delta_width(self):
        for values in ([MASK], [MASK, MASK], [0, MASK]):
            with self.subTest(values=values):
                encoded = self.encode(values)
                self.decode(encoded, values)
                self.query(encoded, values, MASK, MASK)
        self.assertEqual(unpack_words(pack_deltas([MASK]))[0] & 255, 0)
        self.assertEqual(unpack_words(pack_deltas([0, MASK]))[0] & 255, 64)

    def test_seeded_monotone_u64_inputs_against_python_oracle(self):
        for seed in (0xDA7A, 7, 0x5EEDC0DE):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                value = rng.getrandbits(64)
                values = [value]
                for _ in range(255):
                    remaining = MASK - value
                    delta = rng.randrange(min(remaining, 1 << 24) + 1)
                    value += delta
                    values.append(value)
                encoded = self.encode(values)
                self.decode(encoded, values)
                for _ in range(12):
                    left = rng.getrandbits(64)
                    right = rng.getrandbits(64)
                    self.query(encoded, values, min(left, right), max(left, right))

    def test_one_bit_delta_fast_path_against_oracle_at_limb_edges(self):
        # Width one stores 64 adjacent deltas per packed word. Exercise both
        # sides of those boundaries and the independent 64-row mask limbs.
        for rows in (2, 3, 63, 64, 65, 66, 127, 128, 129, 192, 193, 255, 256):
            delta_count = rows - 1
            sparse = [0] * delta_count
            for position in (0, 1, 62, 63, 64, 126, 127, 128, 190, 191, 192, 254):
                if position < delta_count:
                    sparse[position] = 1
            patterns = (
                [1] * delta_count,
                sparse,
                [i & 1 for i in range(delta_count)],
            )
            for pattern_index, increments in enumerate(patterns):
                with self.subTest(rows=rows, pattern=pattern_index):
                    base = 41
                    values = [base]
                    for delta in increments:
                        values.append(values[-1] + delta)
                    encoded = self.encode(values)
                    self.assertEqual(unpack_words(encoded)[0] & 255,
                                     1 if any(increments) else 0)
                    self.decode(encoded, values)
                    for lower, upper in ((base, base), (base + 1, base + 1),
                                         (base, base + 1), (base + 2, base + 9),
                                         (MASK, 0)):
                        self.query(encoded, values, lower, upper)

    def test_one_bit_delta_exhaustive_short_patterns_and_u64_edge(self):
        # Exhaust every binary delta stream through four increments. This
        # covers repeated values, every local transition and a zero-width
        # singleton adjacent to the specialized path's width-one blocks.
        for rows in range(1, 6):
            delta_count = rows - 1
            for bits in range(1 << delta_count):
                values = [17]
                for position in range(delta_count):
                    values.append(values[-1] + ((bits >> position) & 1))
                with self.subTest(rows=rows, bits=bits):
                    encoded = self.encode(values)
                    self.decode(encoded, values)
                    self.query(encoded, values, 17, 18)

        high_values = [MASK - 3, MASK - 2, MASK - 2, MASK - 1, MASK]
        high = self.encode(high_values)
        self.decode(high, high_values)
        self.query(high, high_values, MASK - 2, MASK)
        self.query(high, high_values, MASK - 1, MASK - 1)

        # A checksum-correct width-one block that overflows while decoding is
        # malformed; the range fast path must validate it too.
        overflowing = rewrite_checksum(self.encode([MASK - 1, MASK]), words=[1])
        words = unpack_words(overflowing)
        words[1] = MASK
        words[-1] = checksum(words[:-1])
        overflowing = struct.pack(f"<{len(words)}Q", *words)
        self.decode(overflowing, [MASK - 1, MASK], expected_status=1)
        self.query(overflowing, [MASK - 1, MASK], 0, MASK, expected_status=1)

        for reversed_values in ([3, 2], [4, 5, 4], [2, 1, 1]):
            with self.subTest(reversed_values=reversed_values):
                self.run_tool(b"E" + expected_values(reversed_values), expected_status=1)

    def test_invalid_encode_requests_and_corrupt_or_noncanonical_blocks(self):
        for raw in (b"", b"E", b"E\x00", b"E" + bytes(257 * 8),
                    b"E" + struct.pack("<2Q", 2, 1), b"E" + b"\x00" * (8 * 257 + 1)):
            with self.subTest(request=raw[:12]):
                self.run_tool(raw, expected_status=1)

        good = self.encode([5, 6, 7])
        damaged = bytearray(good)
        damaged[-1] ^= 0x80
        invalid = [bytes(damaged), good[:-1], good + b"\0",
                   rewrite_checksum(good, header=(3 << 8) | 3),
                   rewrite_checksum(good, header=(3 << 8) | 65)]
        # The canonical width-one payload uses two low bits. Nonzero unused
        # high bits must remain invalid even when the outer checksum is fixed.
        changed_words = unpack_words(good)[2:-1]
        changed_words[0] |= 1 << 63
        invalid.append(rewrite_checksum(good, words=changed_words))
        for encoded in invalid:
            with self.subTest(block=encoded[:16]):
                self.decode(encoded, [5, 6, 7], expected_status=1)
                self.query(encoded, [5, 6, 7], 0, MASK, expected_status=1)
        self.run_tool(b"D", expected_status=1)
        self.run_tool(b"Q" + struct.pack("<Q", 1), expected_status=1)
        self.run_tool(b"X" + good, expected_status=1)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.out))
    delta_tool = out / "delta_tool/program"
    native_main(argv=[__file__])
