# SPDX-License-Identifier: Apache-2.0
"""Build CBJ1 groups independently and check read-only recovery at torn boundaries."""

import argparse
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_updates import SIZE, packet
else:
    from test_updates import SIZE, packet


def remainder(value):
    for _ in range(8):
        value = (value >> 1) ^ (0x82F63B78 if value & 1 else 0)
    return value


TABLE = tuple(map(remainder, range(256)))


def crc32c(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc = TABLE[(crc ^ byte) & 255] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def header(first, count):
    span = struct.pack("<QQ", first, count)
    return struct.pack("<4sI", b"CBJ1", crc32c(span)) + span


def group(first, records):
    body = header(first, len(records)) + b"".join(records)
    return body + struct.pack("<4sIQ", b"END1", crc32c(body), first + len(records) - 1)


def reply(groups, rows, valid_bytes, trailing_bytes=0):
    return f"{groups}\n{rows}\n{valid_bytes}\n{trailing_bytes}\n".encode()


def flip(data, offset):
    return data[:offset] + bytes([data[offset] ^ 1]) + data[offset+1:]


class RecoveryCases:
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "JOURNAL"
        self.first = self.group(1, [packet(0, 1, 1)])
        self.second = self.group(2, [packet(0, 2, 2), packet(63, 1, 3)])

    def check(self, data, expected=None, *, scanner=None):
        if data is not None:
            self.path.write_bytes(data)
        result = subprocess.run([scanner or self.recover], cwd=self.root, capture_output=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (1 if expected is None else 0, expected or b""),
                         result.stderr[:240])
        self.assertEqual(list(self.root.iterdir()), [] if data is None else [self.path])
        if data is not None:
            self.assertTrue(self.path.read_bytes() == data, "recovery modified the journal")

    def test_missing_empty_and_full_groups(self):
        self.assertEqual(crc32c(b"123456789"), 0xE3069283)
        self.check(None)
        self.check(b"", reply(0, 0, 0))
        data = self.first + self.second
        self.check(data, reply(2, 3, len(data)))
        records = [packet(key, {0: 3, 63: 2}.get(key, 1), key + 4) for key in range(64)]
        data += self.group(4, records)
        self.check(data, reply(3, 67, 67 * SIZE + 3 * (24 + self.footer_size)))

    def test_partial_last_group_keeps_only_complete_prefix(self):
        # Every header and footer cut plus representative tears inside and
        # between records. Trailing bytes must be reported without repair.
        for prefix, tail in ((b"", self.first), (self.first, self.second)):
            cuts = [*range(25), 25, 24 + SIZE // 2, 24 + SIZE - 1, *range(len(tail) - self.footer_size, len(tail))]
            if prefix:
                cuts.extend((24 + SIZE, 25 + SIZE))
            for cut in cuts:
                with self.subTest(prefix=len(prefix), cut=cut):
                    n = int(bool(prefix))
                    self.check(prefix + tail[:cut], reply(n, n, len(prefix), cut))

    def test_corruption_in_any_complete_group_is_fatal(self):
        for suffix in (b"", self.second):
            for offset in (0, 4, 8, 16, 24, 24 + SIZE - 1, *range(24 + SIZE, len(self.first))):
                with self.subTest(offset=offset, suffix=len(suffix)):
                    self.check(flip(self.first, offset) + suffix)
        self.check(self.first + flip(self.second, 24 + SIZE + 100))

    def test_complete_header_must_be_valid_before_incomplete_body(self):
        for first, count in ((2, 0), (2, 65), (2, 2**64 - 1), (0, 1), (1, 1), (3, 1), (2**64 - 1, 1)):
            with self.subTest(first=first, count=count):
                self.check(self.first + self.header(first, count))
        # A corrupt count must not turn a complete group into a plausible tear.
        self.check(self.first + flip(self.second, 16))
        self.check(self.first + flip(self.header(2, 2), 4))

    def test_valid_digest_cannot_hide_invalid_rows_or_reordered_groups(self):
        row = packet(0, 2, 2)
        for offset in (0, 4, 6, 8, 12):
            with self.subTest(header_offset=offset):
                self.check(self.first + self.group(2, [flip(row, offset)]))
        for key, version in ((64, 1), (0, 0), (0, 1), (0, 3), (63, 2)):
            with self.subTest(key=key, version=version):
                self.check(self.first + self.group(2, [packet(key, version, 2)]))
        self.check(self.first + self.group(2, [row, packet(0, 2, 3)]))
        self.check(self.first + self.first)
        self.check(self.second + self.first)
        self.check(self.first + self.second + self.second)


@unittest.skipUnless(__name__ == "__main__", "needs native journal recovery")
class Journal(RecoveryCases, unittest.TestCase):
    group = staticmethod(group)
    header = staticmethod(header)
    footer_size = 16


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recover", type=Path)
    Journal.recover = parser.parse_args().recover.resolve()
    native_main(argv=[__file__])
