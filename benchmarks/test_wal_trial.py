# SPDX-License-Identifier: Apache-2.0
import unittest

from wal_trial import ACK, timings


class JournalTiming(unittest.TestCase):
    def test_exact_group_boundaries(self):
        raw = b"".join(ACK.pack(32*i, 1, 2, 3) for i in range(1, 17))
        self.assertEqual(timings(raw), [3] * 16)
        for bad in (raw[:-1], raw + raw, raw[32:] + raw[:32], ACK.pack(32, 2, 3, 4) + raw[32:]):
            with self.assertRaises(ValueError):
                timings(bad)
