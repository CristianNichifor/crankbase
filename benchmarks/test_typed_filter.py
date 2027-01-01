# SPDX-License-Identifier: Apache-2.0
"""Check unsigned typed-page range filters against an independent Python model."""

import argparse
from pathlib import Path
import random
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_catalog import BYTES, U64, UTF8, evolved, initial, request

TABLE_ID = 0x1020304050607080
REVISION = 2
ROWS = 256
MASK64 = (1 << 64) - 1


def value_payload(column_id, values, *, nulls=None, data=None, offsets=None):
    rows = len(values) if values is not None else ROWS
    bitmap = bytes(nulls if nulls is not None else (rows + 7) // 8)
    if values is not None:
        body = b"".join(struct.pack("<Q", value) for value in values)
        offsets = ()
    else:
        body = bytes(data)
        offsets = tuple(offsets)
    prefix = struct.pack("<4Q", TABLE_ID, REVISION, column_id, rows)
    return prefix + bitmap + b"".join(struct.pack("<Q", at) for at in offsets) + body


def variable_payload(column_id, items, *, nulls):
    offsets = [0]
    data = bytearray()
    for item in items:
        if item is not None:
            data.extend(item)
        offsets.append(len(data))
    return value_payload(column_id, None, nulls=nulls, data=data, offsets=offsets)


def framed(payloads):
    return b"".join(struct.pack("<Q", len(payload)) + payload for payload in payloads)


def page_request(account, scores, score_nulls):
    labels = [None if row % 17 == 0 else ("label-%03d" % row).encode() for row in range(len(account))]
    label_nulls = bytearray((len(labels) + 7) // 8)
    for row, item in enumerate(labels):
        if item is None:
            label_nulls[row // 8] |= 1 << (row % 8)
    blobs = [None if row % 19 == 0 else bytes((row & 255, 0, (row * 7) & 255))
             for row in range(len(account))]
    blob_nulls = bytearray((len(blobs) + 7) // 8)
    for row, item in enumerate(blobs):
        if item is None:
            blob_nulls[row // 8] |= 1 << (row % 8)
    payloads = [
        value_payload(1, account),
        variable_payload(2, labels, nulls=label_nulls),
        variable_payload(3, blobs, nulls=blob_nulls),
        value_payload(4, scores, nulls=score_nulls),
    ]
    return framed(payloads)


def expected_range(values, nulls, low, high):
    words = [0, 0, 0, 0]
    count = 0
    if low <= high:
        for row, value in enumerate(values):
            is_null = (nulls[row // 8] >> (row % 8)) & 1
            if not is_null and low <= value <= high:
                words[row // 64] |= 1 << (row % 64)
                count += 1
    return struct.pack("<5Q", count, *words)


def selected_codec(page, column_index, rows):
    at = 6 * 8
    for index in range(column_index + 1):
        size = struct.unpack_from("<Q", page, at)[0]
        at += 8
        block = page[at:at + size]
        if index == column_index:
            common = 32 + (rows + 7) // 8
            return struct.unpack_from("<Q", block, common)[0] & 255
        at += size
    raise AssertionError("column block missing")


@unittest.skipUnless(__name__ == "__main__", "needs native catalog_tool and typed_page")
class TypedFilter(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-typed-filter-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        first = request(catalog_tool, self.root, "put", initial())
        self.assertEqual(first.returncode, 0, first.stderr[:240])
        next_version = request(catalog_tool, self.root, "add", evolved())
        self.assertEqual(next_version.returncode, 0, next_version.stderr[:240])
        self.page_path = self.root / "PAGE"

    def run_page(self, command, payload=b""):
        return subprocess.run([typed_page], cwd=self.root,
                              input=command.encode("ascii") + b"\n" + payload,
                              capture_output=True, timeout=30)

    def put(self, account, scores=None, score_nulls=None, status=0):
        if scores is None:
            scores = list(account)
        if score_nulls is None:
            score_nulls = bytes((len(account) + 7) // 8)
        request_bytes = page_request(account, scores, score_nulls)
        result = self.run_page("put", request_bytes)
        self.assertEqual(result.returncode, status, result.stderr[:240])
        return result

    def assert_range(self, column_id, values, nulls, low, high, status=0):
        payload = struct.pack("<3Q", column_id, low, high)
        result = self.run_page("range", payload)
        self.assertEqual(result.returncode, status, result.stderr[:240])
        if status == 0:
            self.assertEqual(result.stdout, expected_range(values, nulls, low, high))
        else:
            self.assertEqual(result.stdout, b"")
        return result

    def test_all_numeric_encodings_match_inclusive_unsigned_mask_model(self):
        full = MASK64
        vectors = [
            ("zero", [0] * ROWS, 0),
            ("constant", [full] * ROWS, 65),
            ("runs", [1] * 64 + [2] * 64 + [3] * 64 + [4] * 64, 66),
            ("packed", [row % 256 for row in range(ROWS)], 8),
            ("frame", [full - (row % 16) for row in range(ROWS)], 70),
        ]
        seed_vectors = []
        for seed in (0xC0FFEE, 0xC0FFEF, 0xC0FFF0):
            rng = random.Random(seed)
            seed_vectors.append((f"random-{seed:x}", [rng.getrandbits(64) for _ in range(ROWS)], 64))
        vectors.extend(seed_vectors)

        seen = set()
        for name, account, expected_tag in vectors:
            with self.subTest(codec=name):
                self.page_path.unlink(missing_ok=True)
                nulls = bytearray((ROWS + 7) // 8)
                scores = []
                for row, value in enumerate(account):
                    if row % 7 == 0:
                        nulls[row // 8] |= 1 << (row % 8)
                        scores.append(0)
                    else:
                        scores.append(value)
                self.put(account, scores, nulls)
                page = self.page_path.read_bytes()
                tag = selected_codec(page, 0, ROWS)
                seen.add(tag)
                self.assertEqual(tag, expected_tag)

                boundaries = [0, 1, 63, 64, 127, 128, ROWS - 1, MASK64]
                ranges = [(0, MASK64), (7, 7), (0, 0), (1, 64),
                          (64, 128), (MASK64 - 17, MASK64),
                          (MASK64, 0)]
                for low, high in ranges:
                    self.assert_range(1, account, bytes(32), low, high)
                    self.assert_range(4, scores, bytes(nulls), low, high)
                for key in boundaries:
                    self.assert_range(1, account, bytes(32), key, key)
        self.assertTrue({0, 65, 66, 8, 70, 64}.issubset(seen))

    def test_random_ranges_across_seeds_match_python_and_exclude_nulls(self):
        for seed in (41, 42, 0x1234ABCD):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                account = [rng.getrandbits(64) for _ in range(ROWS)]
                scores = [rng.randrange(1 << 12) for _ in range(ROWS)]
                nulls = bytearray((ROWS + 7) // 8)
                for row in range(ROWS):
                    if rng.randrange(5) == 0:
                        nulls[row // 8] |= 1 << (row % 8)
                        scores[row] = 0
                self.page_path.unlink(missing_ok=True)
                self.put(account, scores, nulls)
                for _ in range(24):
                    low, high = sorted((rng.getrandbits(64), rng.getrandbits(64)))
                    self.assert_range(1, account, bytes(32), low, high)
                    self.assert_range(4, scores, bytes(nulls), low, high)

    def test_invalid_requests_and_unsigned_empty_range(self):
        account = [row for row in range(ROWS)]
        self.put(account)
        empty = self.assert_range(1, account, bytes(32), 100, 99)
        self.assertEqual(empty.stdout, bytes(40))
        for payload in (b"", struct.pack("<2Q", 1, 2), struct.pack("<4Q", 1, 2, 3, 4),
                        struct.pack("<3Q", 99, 0, MASK64),
                        struct.pack("<3Q", 2, 0, MASK64),
                        struct.pack("<3Q", 3, 0, MASK64)):
            result = self.run_page("range", payload)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
        self.assertNotEqual(self.run_page("ranges", struct.pack("<3Q", 1, 0, 1)).returncode, 0)
        self.assertNotEqual(self.run_page("range", struct.pack("<3Q", 1, 0, 1) + b"x").returncode, 0)

    def test_corrupt_page_is_rejected_without_partial_filter_results(self):
        account = [((row * 37) ^ (row >> 2)) for row in range(ROWS)]
        self.put(account)
        original = self.page_path.read_bytes()
        for at in (0, 8, 40, len(original) // 2, len(original) - 1):
            changed = bytearray(original)
            changed[at] ^= 0x80
            self.page_path.write_bytes(changed)
            with self.subTest(offset=at):
                result = self.run_page("range", struct.pack("<3Q", 1, 0, MASK64))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
        self.page_path.write_bytes(original)
        self.assert_range(1, account, bytes(32), 0, MASK64)


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.out))
    catalog_tool = out / "catalog_tool/program"
    typed_page = out / "typed_page/program"
    native_main(argv=[__file__])
