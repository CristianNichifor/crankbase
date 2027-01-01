# SPDX-License-Identifier: Apache-2.0
"""Pin the independent realistic benchmark model to the Crank PRNG contract."""

import struct
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from density import candidates
from realistic_model import (COLUMNS, NUMERIC_COLUMNS, PAGES, ROWS_PER_PAGE, SEED,
                             Xoshiro256StarStar, _null_mode, blocks, summary)


class RealisticModel(unittest.TestCase):
    def test_xoshiro_and_lemire_known_answers(self):
        rng = Xoshiro256StarStar()
        self.assertEqual([rng.next_u64() for _ in range(5)], [
            8383056825851388634,
            15444984602827326595,
            9583716281102259919,
            5927544587769796588,
            1647100358309998359,
        ])
        rng = Xoshiro256StarStar()
        self.assertEqual([rng.below(n) for n in (100, 16, 113, 36, 100)], [45, 13, 58, 11, 8])

    def test_page_column_block_order_and_payload_shapes(self):
        values = list(blocks())
        self.assertEqual(len(values), PAGES * COLUMNS)
        # Page zero columns 0..4 are timestamp, country, tenant, status and bool.
        first = values[0]
        self.assertEqual(len(first), 32 + 256 * 8 + 8)
        numeric = struct.unpack_from("<256Q", first, 32)
        self.assertEqual(numeric[:3], (1_700_000_000, 1_700_000_060, 1_700_000_120))
        country = struct.unpack_from("<256Q", values[1], 32)
        tenant = struct.unpack_from("<256Q", values[2], 32)
        status = struct.unpack_from("<256Q", values[3], 32)
        boolean = struct.unpack_from("<256Q", values[4], 32)
        self.assertEqual(country[:4], (0, 0, 0, 0))
        self.assertEqual(tenant[:3], (0, 0, 0))
        self.assertEqual(status[:4], (0, 1, 2, 3))
        self.assertEqual(boolean[:4], (0, 1, 0, 1))

        # First drifting numeric column consumes the first xoshiro word.
        first_random = 8383056825851388634
        expected_float = struct.unpack("<Q", struct.pack(
            "<d", (first_random >> 11) * (2.0 ** -53)))[0]
        drift = values[100]
        self.assertEqual(struct.unpack_from("<Q", drift, 32)[0], expected_float)
        odd_metric = struct.unpack_from("<256Q", values[101], 32)
        odd_rng = Xoshiro256StarStar()
        for _ in range(256):
            odd_rng.next_u64()
        odd_word = odd_rng.next_u64()
        self.assertEqual(odd_metric[0], 101 + odd_word % 3)
        size = struct.unpack_from("<Q", drift, 32 + 256 * 8)[0]
        self.assertEqual(size, min(len(words) for _, words in
                                   candidates(list(struct.unpack_from("<256Q", drift, 32)))) * 8)

        sparse = values[NUMERIC_COLUMNS]
        self.assertGreaterEqual(len(sparse), 32 + 257 * 2)
        offsets = struct.unpack_from("<257H", sparse, 32)
        raw = sparse[32 + 257 * 2:]
        self.assertEqual(offsets[0], 0)
        self.assertEqual(offsets[-1], len(raw))
        self.assertTrue(all(left <= right for left, right in zip(offsets, offsets[1:])))

    def test_packed_density_blocks_and_compact_sparse_offsets(self):
        raw_blocks = list(blocks())
        packed_blocks = list(blocks(packed=True))
        self.assertEqual(len(raw_blocks), len(packed_blocks))
        for column in (0, 100, 101, 899):
            raw = raw_blocks[column]
            packed = packed_blocks[column]
            values = list(struct.unpack_from("<256Q", raw, 32))
            words = min(candidates(values), key=lambda candidate: len(candidate[1]))[1]
            encoded_size = len(words) * 8
            self.assertEqual(struct.unpack_from("<Q", packed, 32)[0], encoded_size)
            self.assertEqual(packed[40:], struct.pack(f"<{len(words)}Q", *words))
        for column in (NUMERIC_COLUMNS, COLUMNS - 1):
            self.assertEqual(packed_blocks[column], raw_blocks[column])

    def test_mode_aware_compact_blocks(self):
        self.assertEqual(_null_mode(b"\x00", 8), (b"\x00", 0))
        self.assertEqual(_null_mode(b"\xff", 8), (b"\x01", 0))
        self.assertEqual(_null_mode(b"\x01", 8), (b"\x02\x01", 1))

        raw_blocks = list(blocks())
        packed_blocks = list(blocks(packed=True))
        compact_blocks = list(blocks(compact=True))
        self.assertEqual(len(compact_blocks), PAGES * COLUMNS)
        for column in (0, 100, 101, 899):
            raw = raw_blocks[column]
            compact = compact_blocks[column]
            values = list(struct.unpack_from("<256Q", raw, 32))
            words = min(candidates(values), key=lambda candidate: len(candidate[1]))[1]
            size = len(words) * 8
            self.assertEqual(compact[0], 0)
            self.assertEqual(struct.unpack_from("<Q", compact, 1)[0], size)
            self.assertEqual(compact[9:], struct.pack(f"<{len(words)}Q", *words))
            self.assertEqual(len(compact), len(packed_blocks[column]) - 31)

        for column in (NUMERIC_COLUMNS, COLUMNS - 1):
            raw = raw_blocks[column]
            compact = compact_blocks[column]
            nulls = raw[:32]
            offsets = struct.unpack_from("<257H", raw, 32)
            data = raw[32 + 257 * 2:]
            lengths = bytes(offsets[row + 1] - offsets[row] for row in range(256)
                            if not (nulls[row // 8] >> (row % 8)) & 1)
            self.assertEqual(compact, b"\x02" + nulls + lengths + data)

    def test_summary_exact_counts_accounting_and_digest(self):
        result = summary()
        self.assertEqual(result, {
            "seed": SEED,
            "pages": 4,
            "rows_per_page": 256,
            "rows": 1024,
            "columns": 1500,
            "metadata_columns": 100,
            "numeric_columns": 900,
            "sparse_columns": 600,
            "counts": {
                "numeric": 921600,
                "null": 491842,
                "categorical": 92049,
                "variable": 30509,
            },
            "logical_bytes": 10026036,
            "encoded_payload_bytes": 6263804,
            "wire_bytes": 11480436,
            "packed_bytes": 7718204,
            "metadata_bytes": 1454400,
            "bitmap_bytes": 192000,
            "offset_bytes": 1233600,
            "previous_offset_bytes": 4934400,
            "size_word_bytes": 28800,
            "density_bytes": 3610568,
            "numeric_raw_bytes": 7372800,
            "sparse_value_bytes": 2653236,
            "previous_wire_bytes": 15181236,
            "sha256": "08f8e7dd6ea900e54308cc3afc473b9aaf6f1757f6bd62c1f14a588b3929875e",
            "packed_sha256": "d5ed896476967fde596ed4951b654d184583a909ac875b64ddd8d2bc7c3cbe86",
            "previous_sha256": "8b67e18302bf33253c58d37b28dd118cf8da99eb1c6cd816087910c691c8ff46",
            "compact_bytes": 6497962,
            "compact_sha256": "81a8780411e10e00f13758adfa5295072c931badd43453b9324ce20442874865",
            "compact_metadata_bytes": 234158,
            "compact_bitmap_bytes": 76800,
            "compact_mode_bytes": 6000,
            "compact_length_bytes": 122558,
        })
        self.assertEqual(result["wire_bytes"], result["metadata_bytes"] + result["numeric_raw_bytes"]
                         + result["sparse_value_bytes"])
        self.assertEqual(result["packed_bytes"], result["bitmap_bytes"] + result["offset_bytes"]
                         + result["size_word_bytes"] + result["density_bytes"]
                         + result["sparse_value_bytes"])
        self.assertEqual(result["previous_wire_bytes"], result["metadata_bytes"]
                         + result["previous_offset_bytes"] - result["offset_bytes"]
                         + result["numeric_raw_bytes"] + result["sparse_value_bytes"])
        self.assertEqual(result["compact_metadata_bytes"], result["compact_mode_bytes"]
                         + result["compact_bitmap_bytes"] + result["compact_length_bytes"]
                         + result["size_word_bytes"])
        self.assertEqual(result["compact_bytes"], result["compact_metadata_bytes"]
                         + result["density_bytes"] + result["sparse_value_bytes"])
        self.assertEqual(result["counts"]["null"] + result["counts"]["categorical"]
                         + result["counts"]["variable"], 4 * 600 * ROWS_PER_PAGE)


if __name__ == "__main__":
    unittest.main()
