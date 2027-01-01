# SPDX-License-Identifier: Apache-2.0
"""Independent byte oracle for deterministic decimal-float block encoding."""

import argparse
import math
from pathlib import Path
import random
import struct
import subprocess
import unittest

MAGIC = 0x31434644
MASK = (1 << 64) - 1
SEED = 14695981039346656037
PRIME = 1099511628211
MAX_EXACT_INT = (1 << 53) - 1


def mix(state, word):
    return ((state ^ word) * PRIME) & MASK


def checksum(words):
    state = SEED
    for word in words:
        state = mix(state, word)
    return state


def bits_of(value):
    return struct.unpack("<Q", struct.pack("<d", value))[0]


def float_of(bits):
    return struct.unpack("<d", struct.pack("<Q", bits))[0]


def read_words(data):
    if len(data) % 8:
        raise ValueError("word stream length is not aligned")
    return list(struct.unpack(f"<{len(data) // 8}Q", data))


def write_words(words):
    return struct.pack(f"<{len(words)}Q", *words)


def zigzag(value):
    return 2 * value if value >= 0 else 2 * (-(value + 1)) + 1


def bit_width(value):
    return value.bit_length()


def pack_bits(values, width):
    if width == 0:
        return []
    total = len(values) * width
    packed = 0
    limit = (1 << width) - 1
    for index, value in enumerate(values):
        if value < 0 or value > limit:
            raise ValueError("value exceeds requested bit width")
        packed |= value << (index * width)
    return [(packed >> (64 * word)) & MASK for word in range((total + 63) // 64)]


def density_encode(values):
    rows = len(values)
    if not 1 <= rows <= 256:
        raise ValueError("density rows outside 1..256")
    low, high = min(values), max(values)
    run_pairs = []
    for value in values:
        if run_pairs and run_pairs[-1][1] == value:
            run_pairs[-1] = (run_pairs[-1][0] + 1, value)
        else:
            run_pairs.append((1, value))

    if high == 0:
        tag, payload = 0, []
    elif len(run_pairs) == 1 and rows > 1:
        tag, payload = 65, [low]
    else:
        tag, payload = 64, list(values)
        best_words = len(payload)
        run_payload = [word for count, value in run_pairs for word in (count, value)]
        if len(run_payload) < best_words:
            tag, payload, best_words = 66, run_payload, len(run_payload)
        width = bit_width(high)
        packed = pack_bits(values, width)
        if len(packed) < best_words:
            tag, payload, best_words = width, packed, len(packed)
        if low != 0 and high > low:
            delta_width = bit_width(high - low)
            delta_payload = [low, *pack_bits([value - low for value in values], delta_width)]
            if len(delta_payload) < best_words:
                tag, payload = 66 + delta_width, delta_payload
    prefix = [rows << 8 | tag, *payload]
    return [*prefix, checksum(prefix)]


def scaled_integer(bits, scale):
    if bits == 0x8000000000000000:
        return None
    value = float_of(bits)
    if not math.isfinite(value):
        return None
    factor = float(10 ** scale)
    scaled = value * factor
    if not math.isfinite(scaled) or not scaled.is_integer() or abs(scaled) > MAX_EXACT_INT:
        return None
    integer = int(scaled)
    if bits_of(float(integer) / factor) != bits:
        return None
    return integer


def decimal_candidate(raw_bits, scale):
    rows = len(raw_bits)
    exceptions = []
    bitmap = [0, 0, 0, 0]
    encoded_values = []
    for row, bits in enumerate(raw_bits):
        integer = scaled_integer(bits, scale)
        if integer is None:
            bitmap[row // 64] |= 1 << (row % 64)
            exceptions.append(bits)
            encoded_values.append(0)
        else:
            encoded_values.append(zigzag(integer))
    density = density_encode(encoded_values)
    prefix = [MAGIC, rows, 1, scale, len(exceptions), *bitmap, len(density), *exceptions, *density]
    return [*prefix, checksum(prefix)]


def encode_words(raw_bits):
    if not 1 <= len(raw_bits) <= 256:
        raise ValueError("row count outside 1..256")
    if any(type(word) is not int or not 0 <= word <= MASK for word in raw_bits):
        raise ValueError("raw bits outside u64")
    candidates = [(len(decimal_candidate(raw_bits, scale)), scale,
                   decimal_candidate(raw_bits, scale)) for scale in range(7)]
    _, _, best = min(candidates, key=lambda item: (item[0], item[1]))
    raw_prefix = [MAGIC, len(raw_bits), 0, 0, *raw_bits]
    raw = [*raw_prefix, checksum(raw_prefix)]
    return best if len(best) < len(raw) else raw


def valid_raw_request(bits):
    return write_words(bits)


def rebuild_checksum(words):
    words[-1] = checksum(words[:-1])
    return write_words(words)


def cases():
    price_values = [12.34, -9.99, 0.01, 1234.56, -0.5, 0.0]
    yield "scaled prices", [bits_of(value) for value in price_values]
    yield "different decimal exponents", [bits_of(value) for value in
          (1.0, 1.25, 0.001, -123.456, 2.5e-5, 1e6)]
    yield "mixed exact exceptions", [
        bits_of(1.25), 0x8000000000000000, bits_of(-2.5), 1,
        0x7FF0000000000000, 0xFFF0000000000000,
        0x7FF8000000000001, 0x7FF8000000000042,
        bits_of(9007199254740991.0), bits_of(9007199254740992.0),
        bits_of(-9007199254740992.0), bits_of(1e308), bits_of(0.125),
    ]
    yield "negative and subnormal", [bits_of(value) for value in
          (-1.0, -0.125, -0.000001, 5e-324, -5e-324, 0.0)]
    rng = random.Random(0xDEC1A1)
    yield "random raw bit patterns", [rng.getrandbits(64) for _ in range(256)]
    yield "random scaled integers", [bits_of((rng.randrange(-100000, 100000)) / 1000.0)
                                      for _ in range(128)]


@unittest.skipUnless(__name__ == "__main__", "needs native decimal_tool")
class DecimalFloat(unittest.TestCase):
    def run_tool(self, request, status=0):
        result = subprocess.run([decimal_tool], input=request, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, status, result.stderr[:240])
        if status != 0:
            self.assertEqual(result.stdout, b"")
        return result.stdout

    def encode(self, raw_bits):
        expected = write_words(encode_words(raw_bits))
        first = self.run_tool(b"E" + valid_raw_request(raw_bits))
        again = self.run_tool(b"E" + valid_raw_request(raw_bits))
        self.assertEqual(first, expected)
        self.assertEqual(again, first)
        return first

    def decode(self, encoded, raw_bits, status=0):
        output = self.run_tool(b"D" + encoded, status)
        if status == 0:
            self.assertEqual(output, valid_raw_request(raw_bits))
        return output

    def test_roundtrip_special_decimal_and_random_bit_corpora(self):
        for name, raw_bits in cases():
            with self.subTest(case=name):
                encoded = self.encode(raw_bits)
                self.decode(encoded, raw_bits)
                words = read_words(encoded)
                self.assertEqual(words[0], MAGIC)
                self.assertEqual(words[1], len(raw_bits))
        random_fallback = read_words(self.encode(cases_for("random raw bit patterns")))[2]
        self.assertEqual(random_fallback, 0, "random IEEE bits should exercise canonical raw fallback")

    def test_malformed_shapes_checksums_bitmaps_modes_and_noncanonical_scales(self):
        price_bits = [bits_of(1.0)] * 256
        encoded = self.encode(price_bits)
        words = read_words(encoded)
        corruptions = []
        damaged = list(words)
        damaged[-1] ^= 1
        corruptions.append(write_words(damaged))
        corruptions.extend((encoded[:-1], encoded + b"\x00", b""))
        bad_mode = list(words)
        bad_mode[2] = 9
        corruptions.append(rebuild_checksum(bad_mode))
        bad_rows = list(words)
        bad_rows[1] = 0
        corruptions.append(rebuild_checksum(bad_rows))
        for malformed in corruptions:
            with self.subTest(encoded=malformed[:24]):
                self.decode(malformed, price_bits, status=1)

        raw = self.encode(price_bits)
        # Scale one is valid and same length for this input, but scale zero wins
        # the canonical tie-break. Re-encoding must reject the alternate scale.
        alternative = decimal_candidate(price_bits, 1)
        self.assertEqual(len(alternative), len(read_words(raw)))
        self.assertNotEqual(alternative, read_words(raw))
        self.decode(write_words(alternative), price_bits, status=1)

        exception_bits = [bits_of(1.25)] * 128 + [0x8000000000000000,
                         0x7FF0000000000000, 0x7FF8000000000001] + [bits_of(1.25)] * 125
        decimal = self.encode(exception_bits)
        decimal_words = read_words(decimal)
        self.assertEqual(decimal_words[2], 1)
        bad_count = list(decimal_words)
        bad_count[4] ^= 1
        self.decode(rebuild_checksum(bad_count), exception_bits, status=1)
        bad_bitmap = list(decimal_words)
        bad_bitmap[5] ^= 1
        self.decode(rebuild_checksum(bad_bitmap), exception_bits, status=1)

    def test_row_bounds_and_rejects_bad_commands(self):
        for raw in (b"", b"E", b"D", b"X" + write_words([MAGIC])):
            with self.subTest(request=raw[:12]):
                self.run_tool(raw, status=1)
        self.run_tool(b"E" + bytes(257 * 8), status=1)
        self.run_tool(b"E" + bytes(7), status=1)
        self.run_tool(b"D" + bytes(8), status=1)
        for rows in (1, 256):
            values = [bits_of(-0.25)] * rows
            encoded = self.encode(values)
            self.decode(encoded, values)


def cases_for(name):
    for case_name, raw_bits in cases():
        if case_name == name:
            return raw_bits
    raise AssertionError(name)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.out))
    decimal_tool = out / "decimal_tool/program"
    native_main(argv=[__file__])
