# SPDX-License-Identifier: Apache-2.0
"""Independent byte oracle for front-coded string blocks."""

import argparse
import os
from pathlib import Path
import random
import struct
import subprocess
import unittest


def bitmap(values):
    if not 1 <= len(values) <= 256:
        raise ValueError("invalid row count")
    result = bytearray((len(values) + 7) // 8)
    for i, value in enumerate(values):
        if value is None:
            result[i // 8] |= 1 << (i % 8)
        elif not isinstance(value, bytes) or len(value) > 128:
            raise ValueError("invalid value")
    return bytes(result)


def source(values):
    offsets = [0]
    for value in values:
        offsets.append(offsets[-1] + len(value or b""))
    return (bitmap(values) + struct.pack(f"<{len(offsets)}H", *offsets)
            + b"".join(v for v in values if v is not None))


def raw(values):
    bits = bitmap(values)
    present = [v for v in values if v is not None]
    header = b"\x01" if not present else b"\x02" + bits if any(bits) else b"\x00"
    return header + bytes(map(len, present)) + b"".join(present)


def encode(values):
    literal = raw(values)
    present = [v for v in values if v is not None]
    if len(present) < 2:
        return literal
    prefixes = bytes(len(os.path.commonprefix(pair))
                     for pair in zip(present, present[1:]))
    suffixes = b"".join(v[n:] for v, n in zip(present, b"\0" + prefixes))
    head = len(literal) - sum(map(len, present))
    coded = bytes([literal[0] | 64]) + literal[1:head] + prefixes + suffixes
    return min(literal, coded, key=len)


def request(command, values_or_rows, payload):
    rows = values_or_rows if isinstance(values_or_rows, int) else len(values_or_rows)
    return command + struct.pack("<H", rows) + payload


@unittest.skipUnless(__name__ == "__main__", "needs native front strings tool")
class FrontStrings(unittest.TestCase):
    def run_tool(self, payload, expected=None):
        result = subprocess.run([str(binary)], input=payload, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, int(expected is None), result.stderr[:240])
        self.assertEqual(result.stdout, expected or b"")

    def check(self, values):
        expected = encode(values)
        self.assertLessEqual(len(expected), len(raw(values)))
        self.run_tool(request(b"E", values, source(values)), expected)
        self.run_tool(request(b"D", values, expected), source(values))
        return expected

    def test_exact_cost_and_null_predictor(self):
        for values in ([b"a", b"a"], [b"abc", b"abd", b"xyz"], [b""], [None] * 256):
            self.assertEqual(self.check(values), raw(values))
        self.assertEqual(self.check([b"abc", None, b"abd"]), b"\x42\x02\x03\x03\x02abcd")
        self.check([None, b"prefix", b"prefix", b"", b"prefix", b"pre", None, b"prefix"])

    def test_boundaries_and_binary(self):
        self.check([bytes(range(128))] * 256)
        self.check([bytes([i]) * 128 for i in range(256)])
        self.check([b"\xff\0\x80" + bytes([i]) for i in range(256)])
        self.check([None] * 254 + [b"", None])

    def test_random(self):
        rng = random.Random(92)
        for rows in (1, 2, 7, 8, 9, 127, 128, 255, 256):
            for prefix in (b"", rng.randbytes(64)):
                self.check([rng.choice([None, b"", prefix + rng.randbytes(rng.randrange(65))])
                            for _ in range(rows)])

    def test_reject_invalid_wire(self):
        valid = encode([b"same", None, b"same"])
        for n in range(len(valid)):
            self.run_tool(request(b"D", 3, valid[:n]))
        self.run_tool(request(b"D", 3, valid + b"!"))
        for block in (raw([b"abc", b"abc"]), b"\x40\x01\x01\x01a",
                      b"\x40\x03\x03\x02abcc", b"\x40\x02\x03\x03ab",
                      b"\x40\x03\x02\x03abc", b"\x80\x00\x00",
                      b"\x02\x80\x00\x00", b"\x02\x00\x00\x00",
                      b"\x41", b"\x00\x81\x00" + bytes(129)):
            self.run_tool(request(b"D", 2, block))

    def test_reject_invalid_source(self):
        for rows in (0, 257):
            self.run_tool(request(b"E", rows, b""))
        for body in (b"\x01" + struct.pack("<3H", 0, 1, 1) + b"x",
                     b"\x00" + struct.pack("<3H", 0, 129, 129) + bytes(129),
                     b"\x00" + struct.pack("<3H", 0, 2, 1) + b"x",
                     source([b"a", None])[:-1], source([b"a", None]) + b"x"):
            self.run_tool(request(b"E", 2, body))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    binary = args.out.resolve() / "front_strings_tool/program"
    from unit_report import native_main
    native_main(argv=[__file__])
