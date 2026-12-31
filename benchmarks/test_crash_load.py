# SPDX-License-Identifier: Apache-2.0
"""Replay both interruption receipts and reject false recovery claims."""

from copy import deepcopy
import unittest

import crash_load


class CrashReceipt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = {}
        for wide, name, size, end in ((False, "row", 320, 1441), (True, "hybrid", 12020, 198331)):
            cls.fixture[name] = dict(crash_load.expected(wide), wal_write_bytes=size, wal_before_retry_bytes=end,
                                     reaped_ns=400_000, rto_ns=10_000_000)

    def test_slow_recovery_reported_separately_from_correctness(self):
        data = deepcopy(self.fixture)
        data["row"]["rto_ns"] = 2_000_000_000
        report = crash_load.render(data)
        self.assertIn("2000.000 ms | No |", report)
        self.assertIn("10.000 ms | Yes |", report)
        self.assertEqual(report.count("16/16"), 2)

    def test_wrong_ack_or_unverified_prefix(self):
        for key in ("ack_sha256", "prefix_sha256", "manifest_before_retry", "retry_sha256", "reopened"):
            with self.subTest(key=key):
                data = deepcopy(self.fixture)
                data["row"][key] = ""
                with self.assertRaises(ValueError):
                    crash_load.render(data)

    def test_single_frame_or_complete_write(self):
        for key, value in (("wal_write_bytes", 80), ("wal_before_retry_bytes", 1600),
                           ("reaped_ns", 0), ("reaped_ns", 10_000_000), ("rto_ns", -1)):
            with self.subTest(key=key):
                data = deepcopy(self.fixture)
                data["row"][key] = value
                with self.assertRaises(ValueError):
                    crash_load.render(data)

    def test_damaged_prior_checkpoint_or_replacement(self):
        for key in ("original_snapshot", "replacement", "restored", "hot_rows", "checkpoint_write_bytes"):
            with self.subTest(key=key):
                data = deepcopy(self.fixture)
                data["hybrid"][key] = None
                with self.assertRaises(ValueError):
                    crash_load.render(data)
