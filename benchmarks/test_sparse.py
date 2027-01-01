# SPDX-License-Identifier: Apache-2.0
"""Independent byte model for the experimental CSD1 metadata stream."""

from hashlib import sha256
import struct
import subprocess
import sys
import unittest


MASK = (1 << 64) - 1
ENTRY = struct.Struct("<IIQQ")
REQUEST = struct.Struct("<IIIIQQ")


def advance(byte):
    value = byte << 56
    for _ in range(8):
        value = ((value << 1) ^ (0x42F0E1EBA9EA3693 if value >> 63 else 0)) & MASK
    return value


TABLE = tuple(map(advance, range(256)))


def crc64(data):
    value = 0
    for byte in data:
        value = TABLE[(value >> 56) ^ byte] ^ ((value << 8) & MASK)
    return value


def reference(width, entries, extent):
    """Build pages even for malformed descriptors to test semantic validation."""
    output = bytearray()
    root = 0
    for start in range(0, max(1, len(entries)), 169):
        header = struct.pack("<4sIIIQQ", b"CSD1", width, len(entries), start, extent, root)
        body = header + b"".join(entries[start:start + 169])
        root = crc64(body)
        output.extend(body + struct.pack("<Q", root))
    return bytes(output), root


def records(width, step):
    return [ENTRY.pack(key, 1, i, TABLE[key % 256])
            for i, key in enumerate(range(0, width, step))]


class SparseModel(unittest.TestCase):
    def test_check_value_and_directory_lengths(self):
        self.assertEqual(crc64(b"123456789"), 0x6C40DF5F0B497347)
        for count, size in ((0, 40), (1, 64), (169, 4096), (170, 4160), (338, 8192)):
            data, root = reference(1500, records(count, 1), count)
            self.assertEqual(len(data), size)
            self.assertEqual(root, int.from_bytes(data[-8:], "little"))


@unittest.skipUnless(__name__ == "__main__", "needs native sparse directory adapter")
class SparseNative(unittest.TestCase):
    def invoke(self, mode, width, count, extent, body, *, target=0, root=0, reject=False):
        command = REQUEST.pack(mode, width, count, target, extent, root)
        result = subprocess.run([sys.argv[1]], input=command + body, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, int(reject), result.stderr)
        if reject and mode:
            self.assertEqual(result.stdout, b"")
        return result.stdout

    def check_directory(self, width, entries, extent, target, expected):
        pages, root = reference(width, entries, extent)
        raw = b"".join(entries)
        written = self.invoke(0, width, len(entries), extent, raw)
        self.assertEqual(written, pages)
        actual = self.invoke(1, width, len(entries), extent, written, target=target, root=root)
        self.assertEqual(actual, expected)
        return written

    def test_density_matrix(self):
        print("### Sparse directory bytes verified against the independent model\n")
        print("| Logical columns | Present | Pages | Bytes | SHA-256 |")
        print("| ---: | ---: | ---: | ---: | --- |")
        for width in (10, 1500, 100000):
            for step in (100, 10, 1):
                entries = records(width, step)
                target = (len(entries) - 1) * step
                written = self.check_directory(width, entries, len(entries), target, entries[-1])
                print(f"| {width:,} | {len(entries):,} | {(len(entries)+168)//169:,} "
                      f"| {len(written):,} | `{sha256(written).hexdigest()}` |")
        print("\nDirectory bytes exclude payload. The stream adapter reuses a 4,096-byte page.\n")

    def test_empty_missing_boundaries_and_offsets_above_four_gib(self):
        self.check_directory(10, [], 0, 0, bytes(24))
        self.check_directory(1500, records(1500, 4), 375, 3, bytes(24))
        for count in (168, 169, 170, 337, 338, 339):
            entries = records(count, 1)
            for key in (0, count - 1):
                self.check_directory(count, entries, count, key, entries[key])
        entries = [ENTRY.pack(1, 0xFFFFFFFF, 0, MASK), ENTRY.pack(8, 2, 0xFFFFFFFF, 0),
                   ENTRY.pack(0xFFFFFFFE, 1, 0x100000001, 7)]
        self.check_directory(0xFFFFFFFF, entries, 0x100000002, 0xFFFFFFFE, entries[-1])

    def test_invalid_entries_rejected_even_when_resealed(self):
        good = records(340, 1)
        for i, bad in ((169, (168, 1, 169, 0)), (169, (120, 1, 169, 0)),
                       (339, (340, 1, 339, 0)), (169, (169, 0, 169, 0)),
                       (169, (169, 1, 168, 0)), (169, (169, 1, 170, 0)),
                       (169, (169, 1, MASK, 0)), (339, (339, 2, 339, 0))):
            entries = good.copy()
            entries[i] = ENTRY.pack(*bad)
            pages, root = reference(340, entries, 340)
            self.invoke(0, 340, 340, 340, b"".join(entries), reject=True)
            self.invoke(1, 340, 340, 340, pages, root=root, reject=True)
        for extent in (339, 341, MASK):
            pages, root = reference(340, good, extent)
            self.invoke(1, 340, 340, extent, pages, root=root, reject=True)

    def test_corruption_after_match_must_withhold_result(self):
        entries = records(340, 1)
        pages, root = reference(340, entries, 340)
        # Recompute the final page's checksum with a spliced predecessor.
        tail = bytearray(pages[8192:-8])
        tail[24] ^= 1
        other = crc64(tail)
        self.invoke(1, 340, 340, 340, pages[:8192] + tail + struct.pack("<Q", other),
                    root=other, reject=True)
        for i in (0, 4, 8, 12, 16, 24, 32, 48, 4095, 4096, 8191, len(pages)-1):
            corrupt = bytearray(pages)
            corrupt[i] ^= 1
            self.invoke(1, 340, 340, 340, corrupt, root=root, reject=True)
        for body in (pages[:-1], pages[:4096], pages + b"x", pages[4096:8192] + pages):
            self.invoke(1, 340, 340, 340, body, root=root, reject=True)
        self.invoke(1, 340, 340, 340, pages, root=root ^ 1, reject=True)
        self.invoke(1, 340, 340, 340, pages, root=root, target=340, reject=True)
        self.invoke(0, 340, 340, 340, b"".join(entries)[:-1], reject=True)
        self.invoke(0, 340, 340, 340, b"".join(entries) + b"x", reject=True)

    def test_projected_payload_length_and_crc(self):
        block = bytes(range(256)) * 16
        entries = [ENTRY.pack(2, len(block), 0, crc64(block))]
        pages, root = reference(10, entries, len(block))
        self.assertEqual(self.invoke(2, 10, 1, len(block), pages + block, target=2, root=root),
                         entries[0])
        for bad in (block[:-1], block + b"x", block[::-1]):
            self.invoke(2, 10, 1, len(block), pages + bad, target=2, root=root, reject=True)
        self.invoke(2, 10, 1, len(block), pages, target=1, root=root, reject=True)


if __name__ == "__main__":
    from unit_report import native_main
    native_main(argv=[__file__, "SparseNative", *sys.argv[2:]])
