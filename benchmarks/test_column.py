# SPDX-License-Identifier: Apache-2.0
"""Unit conversions and scale boundaries without running the large profiles."""

import unittest

if __package__:
    from .column import PEER_ORDERS, PROFILES, metrics, request
else:
    from column import PEER_ORDERS, PROFILES, metrics, request


class Receipt(unittest.TestCase):
    def test_rates_and_strict_rss_threshold(self):
        result = metrics(1_200_000_000_000, 300_000_000_000, 5119)
        self.assertEqual(result["elapsed_ms"], 300_000)
        self.assertEqual(result["effective_mb_s"], 4000)
        self.assertEqual(result["effective_gb_s"], 4)
        self.assertTrue(result["rss_below_5_mib"])
        self.assertFalse(metrics(1, 1, 5120)["rss_below_5_mib"])
        for elapsed, rss in [(0, 1), (1, 0), (-1, 1)]:
            with self.assertRaises(ValueError):
                metrics(1, elapsed, rss)

    def test_peer_order_balance(self):
        names = {"engine", "c", "rust"}
        self.assertEqual(len(set(PEER_ORDERS)), 6)
        for order in PEER_ORDERS:
            self.assertEqual(set(order), names)
        for position in zip(*PEER_ORDERS, strict=True):
            for name in names:
                self.assertEqual(position.count(name), 2)

    def test_profiles(self):
        self.assertEqual(divmod(PROFILES["full"], 65_536), (1525, 57_600))
        self.assertEqual(divmod(PROFILES["scale-sim"], 65_536), (1526, 0))
        self.assertEqual(request(PROFILES["full"]), b"100000000\n")
        self.assertEqual(request(PROFILES["scale-sim"]), b"scale-sim\n")
