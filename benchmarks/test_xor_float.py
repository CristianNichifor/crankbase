# SPDX-License-Identifier: Apache-2.0
"""Independent byte oracle for Gorilla blocks of binary64 bit patterns."""

import argparse
from pathlib import Path
import random
import struct
import subprocess
import unittest


def source(values):
    return struct.pack(f"<{len(values)}Q", *values)


def encode(values):
    """Pack controls in an unbounded Python integer, low bit first."""
    if not 1 <= len(values) <= 256:
        raise ValueError("expected 1..256 rows")
    raw = source(values)
    stream = pos = span = low = 0
    for previous, value in zip(values, values[1:]):
        delta = previous ^ value
        if not delta:
            pos += 1
            continue
        bottom = (delta & -delta).bit_length() - 1
        top = delta.bit_length()
        width = top - bottom
        if low <= bottom and top <= low + span and span <= 12 + width:
            stream |= 1 << pos
            pos += 2
        else:
            low, span = bottom, width
            header = 3 | ((64 - top) << 2) | ((span - 1) << 8)
            stream |= header << pos
            pos += 14
        stream |= (delta >> low) << pos
        pos += span
    packed = raw[:8] + stream.to_bytes((pos + 7) // 8, "little")
    return b"\x01" + packed if len(packed) < len(raw) else b"\x00" + raw


def request(command, rows, body):
    return command + struct.pack("<H", rows) + body


@unittest.skipUnless(__name__ == "__main__", "needs native XOR tool")
class XorFloat(unittest.TestCase):
    def run_tool(self, payload, expected=None):
        result = subprocess.run([str(binary)], input=payload, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, int(expected is None), result.stderr[:240])
        self.assertEqual(result.stdout, expected or b"")

    def check_block(self, values):
        raw = source(values)
        packed = encode(values)
        self.assertLessEqual(len(packed), len(raw) + 1)
        self.run_tool(request(b"E", len(values), raw), packed)
        self.run_tool(request(b"D", len(values), packed), raw)
        return packed

    def test_size_bound_and_ties(self):
        rng = random.Random(92)
        for size in (1, 2, 8, 9, 10, 63, 64, 65, 255, 256):
            packed = self.check_block([rng.getrandbits(64) for _ in range(size)])
            self.assertEqual(packed[0], 0)
            repeated = self.check_block([0x8000000000000000] * size)
            self.assertEqual(len(repeated), 9 + (size + 6) // 8)
        # 14 control bits plus 43 significant bits rounds up to eight bytes.
        self.assertEqual(self.check_block([0, (1 << 43) - 1])[0], 0)
        self.assertEqual(self.check_block([0, (1 << 42) - 1])[0], 1)

    def test_binary64_payloads(self):
        patterns = [0, 1 << 63, 1, (1 << 52) - 1, 1 << 52, 0x7FEFFFFFFFFFFFFF,
                    0x7FF0000000000000, 0xFFF0000000000000, 0x7FF0000000000001,
                    0x7FF8000000000001, 0xFFF8000000000002]
        self.assertEqual(self.check_block([x for x in patterns for _ in range(4)])[0], 1)
        self.check_block([0x3FF0000000000000 + i for i in range(256)])

    def test_windows(self):
        for width in range(1, 65):
            delta = (1 << width) - 1
            self.check_block([0, delta, 0, 1, 0, delta << (64 - width)] + [0] * 8)
        rng = random.Random(901)
        values = [0]
        for _ in range(255):
            values.append(values[-1] ^ (rng.randrange(16) << rng.randrange(61)))
        self.check_block(values)

    def test_bad_requests(self):
        for payload in (b"", b"E", b"D\x01", request(b"E", 0, b""),
                        request(b"D", 257, b""), request(b"?", 1, bytes(8)),
                        request(b"E", 2, bytes(15)), request(b"E", 2, bytes(17)),
                        request(b"E", 256, bytes(2049)), request(b"D", 256, bytes(2050))):
            self.run_tool(payload)

    def test_malformed_stream(self):
        packed = encode([1, 6, 5, 5, 0])
        for end in range(len(packed)):
            self.run_tool(request(b"D", 5, packed[:end]))
        self.run_tool(request(b"D", 5, packed + b"\0"))
        for bad in (bytes(16), bytes(18), b"\x02" + bytes(16), b"\x01" + bytes(16),
                    b"\x01" + bytes(8) + b"\x80"):
            self.run_tool(request(b"D", 2, bad))
        # Reuse before definition, impossible span, zero XOR, nonminimal
        # window, zero reuse payload, redundant redefinition.
        one = 3 | (63 << 2) | (1 << 14)
        for bits in (1, 0x1FF, 0xFF, 0x41FB, one | (1 << 15), one | (one << 15)):
            body = b"\x01" + bytes(8) + bits.to_bytes((bits.bit_length() + 7) // 8, "little")
            self.run_tool(request(b"D", 3, body))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    binary = args.out.resolve() / "xor_float_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
