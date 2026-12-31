# SPDX-License-Identifier: Apache-2.0
"""Validate streaming checkpoint reconstruction against row-oriented fixtures."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import journal_oracle as oracle
from test_selective import expected_sidecar
from test_store import segment_path, write_segment


class JournalOracle(unittest.TestCase):
    def test_interleaved_updates_across_page_with_padded_tail(self):
        count = 257
        samples = [dict(sequence=i + 1) for i in range(count)]
        rows = [(i % 64, i // 64 + 1, *range(2, 1500)) for i in range(count)]
        for a, b in ((0, 20), (255, 256)):
            samples[a], samples[b] = samples[b], samples[a]
            rows[a], rows[b] = rows[b], rows[a]
        with TemporaryDirectory() as work:
            folder = Path(work)
            entry = write_segment(folder, count, 1, rows)
            segment = segment_path(folder, 1).read_bytes()
            index = expected_sidecar(folder, entry, 1500)
        hashes, checksum = oracle.pax(samples)
        self.assertEqual(hashes, {"s0000000000000001": sha256(segment).hexdigest(),
                                  "c0000000000000001": sha256(index).hexdigest()})
        self.assertEqual(checksum, entry[-1])

    def test_invalid_assignments(self):
        for order in ([], [True], [0], [1, 1], [1, 3], [65, *range(2, 65), 1]):
            with self.subTest(order=order), self.assertRaises(ValueError):
                oracle.expected([dict(sequence=i) for i in order])
        with self.assertRaises(ValueError):
            oracle.expected([dict(sequence=1)] * 65537)
