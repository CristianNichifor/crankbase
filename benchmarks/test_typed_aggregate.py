# SPDX-License-Identifier: Apache-2.0
"""Compare filtered sums on reopened adaptive pages with Python integers."""

import argparse
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest

from test_catalog import evolved, fnv64
from test_typed_delta import numeric_payloads, packed_page, page_blocks, reseal
from test_typed_page import framed
from test_typed_publication import invoke
from test_typed_store import COLUMNS, manifest, words

MAX = (1 << 64) - 1


def payloads(keys, values):
    n = len(keys)
    missing = sum((v is None) << i for i, v in enumerate(values))
    return numeric_payloads(keys, [v or 0 for v in values], missing.to_bytes((n + 7) // 8, "little"),
                            [b"Paris"] * n, [None] * n)


@unittest.skipUnless(__name__ == "__main__", "needs native typed_store")
class TypedAggregate(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-typed-aggregate-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "CATALOG").write_bytes(evolved())
        self.rows = []
        self.pages = []

    def append(self, keys, values, command=b"append"):
        raw = payloads(keys, values)
        i = len(self.pages)
        result = invoke(program, self.root, command, words(i) + framed(raw))
        self.assertEqual((result.returncode, result.stdout), (0, b""), result.stderr[:240])
        self.rows.extend({1: k, 4: v} for k, v in zip(keys, values, strict=True))
        page = (self.root / f"PAGE.{i}").read_bytes()
        self.assertEqual(page, packed_page(evolved(), raw, COLUMNS))
        self.pages.append(page)
        return page_blocks(page, 4)[3][32 + (len(keys) + 7) // 8:]

    def check_sum(self, key, low, high, measure, read=None):
        hits = [row[measure] for row in self.rows
                if row[key] is not None and low <= row[key] <= high]
        present = [v for v in hits if v is not None]
        total = sum(present)
        expected = words(len(hits), len(present), total & MAX, total >> 64)
        command = b"sum"
        if read is not None:
            command = b"agg"
            size = sum(len(self.pages[i]) for i in read)
            expected += words(len(read), len(self.pages) - len(read), size,
                              sum(map(len, self.pages)) - size)
        result = invoke(program, self.root, command, words(key, low, high, measure))
        self.assertEqual((result.returncode, result.stdout), (0, expected), result.stderr[:240])

    def reject(self, payload, command=b"sum"):
        result = invoke(program, self.root, command, payload)
        self.assertEqual((result.returncode, result.stdout), (1, b""), result.stderr[:240])

    def test_numeric_zone_manifest_and_inclusive_filters(self):
        groups = [(range(256), [None, 42] * 128),
                  ([300, 301, 302], [None, None, None]),
                  ([MAX, 399], [MAX, 0])]
        for i, (keys, values) in enumerate(groups):
            self.append(keys, values, b"zwrite" if i != 1 else b"append")

        # Reconstruct the entire manifest without using the database decoder.
        body = b"CBTS0002" + manifest(self.pages)[8:48]
        for i, (page, (keys, values)) in enumerate(zip(self.pages, groups, strict=True)):
            present = [v for v in values if v is not None]
            entry = words(len(page), len(keys)) + page[-8:]
            entry += words(min(keys), max(keys), 0, min(present, default=0),
                           max(present, default=0), len(keys) - len(present))
            digest = 0xCBF29CE484222325 ^ i
            for byte in entry:
                digest = ((digest ^ byte) * 0x100000001B3) & MAX
            body += entry + words(digest)
        self.assertEqual((self.root / "PAGES").read_bytes(), body + words(fnv64(body)))
        for key, low, high, measure, read in [
            (1, 0, MAX, 4, [0, 1, 2]), (1, 255, 300, 4, [0, 1]),
            (1, 299, 256, 4, []), (1, 256, 299, 4, []),
            (1, MAX, MAX, 1, [2]), (4, 0, 0, 1, [2]),
            (4, 42, 42, 1, [0, 2]), (4, 0, MAX, 4, [0, 2]),
        ]:
            with self.subTest(key=key, low=low, high=high):
                self.check_sum(key, low, high, measure, read)
                self.check_sum(key, low, high, measure)

        # Retry an existing zoned append. An exact payload has no effect.
        raw = framed(payloads(*groups[1]))
        result = invoke(program, self.root, b"zwrite", words(1) + raw)
        self.assertEqual(result.returncode, 0)
        self.assertEqual((self.root / "PAGES").read_bytes(), body + words(fnv64(body)))
        self.assertEqual(invoke(program, self.root, b"get", words(1)).stdout, raw)

    def test_zone_skips_file_but_full_validation_still_checks_it(self):
        self.append([7], [5], b"zwrite")
        self.append([30, 31], [None, None])
        (self.root / "PAGE.1").unlink()
        self.check_sum(1, 7, 7, 4, [0])
        self.check_sum(4, 0, MAX, 1, [0])
        self.reject(words(1, 7, 7, 4))
        self.reject(words(1, 7, 30, 4), b"agg")
        for column in (0, 2, 3, MAX):
            self.reject(words(1, 8, 8, column), b"agg")
            self.reject(words(column, 8, 8, 4), b"agg")
        valid = words(1, 8, 8, 4)
        for payload in [valid[:-1], valid + b"x", b""]:
            self.reject(payload, b"agg")

    def test_zone_checksums_shapes_and_recomputed_stats(self):
        self.append([10, 11], [None, None], b"zwrite")
        index = self.root / "PAGES"
        original = index.read_bytes()
        outside = words(1, 20, 20, 4)
        for at, wrong in [(48, 0), (56, 257), (72, 12), (88, 1), (104, 7), (112, 3)]:
            # Even valid inner and outer seals cannot hide impossible statistics.
            body = original[:at] + words(wrong) + original[at + 8:-16]
            index.write_bytes(reseal(body + words(fnv64(body[48:]), 0)))
            self.reject(outside, b"agg")

        # A stale but plausible minimum fails the entry seal, then the
        # independent scan of a candidate page if both seals are rewritten.
        body = original[:72] + words(9) + original[80:-16]
        index.write_bytes(reseal(body + original[-16:]))
        self.reject(outside, b"agg")
        index.write_bytes(reseal(body + words(fnv64(body[48:]), 0)))
        self.reject(words(1, 10, 10, 4), b"agg")
        self.reject(outside)
        index.write_bytes(original)
        (self.root / "PAGE.0").write_bytes(self.pages[0][:-1] + bytes([self.pages[0][-1] ^ 1]))
        self.reject(words(1, 10, 10, 4), b"agg")

    def test_legacy_manifest_reads_every_page_without_fabricated_zones(self):
        self.append([1], [2])
        self.check_sum(1, 9, 10, 4, [0])
        self.reject(words(1) + framed(payloads([2], [3])), b"zwrite")
        self.assertEqual((self.root / "PAGES").read_bytes(), manifest(self.pages))

    def test_density_modes_delta_and_cross_page_carries(self):
        rng = random.Random(423)
        n = 256
        keys = [i % 71 for i in range(n)]
        for tag, values in [
            (0, [0] * n),
            (65, [MAX] * n),
            (66, [MAX] * 67 + [0] * 125 + [19] * 64),
            (64, [rng.getrandbits(64) for _ in keys]),
            (7, [rng.randrange(128) for _ in keys]),
            (73, [MAX - (i % 128) for i in range(n)]),
        ]:
            encoded = self.append(keys, values)
            self.assertEqual(encoded[:2], bytes([0, tag]))
        for step in (1, 5):
            encoded = self.append(keys, [MAX - (n - i) * step for i in range(n)])
            self.assertEqual(encoded[0], 1)
        self.append([MAX, 1, 2], [None, MAX, MAX])
        for low, high in [(0, MAX), (9, 20), (0, 0), (70, 70), (MAX, MAX), (1, 0)]:
            for key, measure in [(1, 4), (4, 1), (4, 4), (1, 1)]:
                with self.subTest(key=key, measure=measure, low=low, high=high):
                    self.check_sum(key, low, high, measure)

    def test_null_predicate_null_sum_and_real_zero(self):
        self.append([1, 2, 3], [None, 0, MAX])
        self.append([1, 2, 3], [None, None, 1])
        for key in [1, 2, 3, 4]:
            self.check_sum(1, key, key, 4)
        self.check_sum(4, 0, 0, 1)
        self.check_sum(4, 0, MAX, 4)

    def test_invalid_queries(self):
        valid = words(1, 0, MAX, 4)
        self.reject(valid)
        self.append([5], [1])
        for payload in [valid[:-1], valid + b"x", b""]:
            self.reject(payload)
        for column in (0, 2, 3, MAX):
            self.reject(words(column, 0, 0, 4))
            self.reject(words(1, 0, 0, column))

    def test_late_corruption_even_when_page_has_no_hits(self):
        self.append([1], [MAX])
        keys = list(range(100, 356))
        values = [None] + [5] * 255
        self.append(keys, values)
        query = words(1, 1, 1, 4)
        last = self.pages[-1]
        blocks = page_blocks(last, 4)
        # Recompute page and manifest checksums to reach the block validators.
        damaged = [packed_page(evolved(), payloads(keys, values), COLUMNS, forced_modes={1: 0})]
        for index in range(4):
            changed = list(blocks)
            block = bytearray(changed[index])
            block[64] = 9  # Invalid mode after the 32-byte identity and bitmap.
            changed[index] = bytes(block)
            damaged.append(reseal(last[:48] + framed(changed) + last[-8:]))
        for page in damaged:
            (self.root / "PAGE.1").write_bytes(page)
            (self.root / "PAGES").write_bytes(manifest([self.pages[0], page]))
            self.reject(query)
        (self.root / "PAGE.1").write_bytes(last)
        (self.root / "PAGES").write_bytes(manifest(self.pages)[:-1])
        self.reject(query)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("output", type=Path)
    program = parser.parse_args().output.resolve() / "typed_store/program"
    from unit_report import native_main
    native_main(argv=[__file__])
