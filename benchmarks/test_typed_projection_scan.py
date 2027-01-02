# SPDX-License-Identifier: Apache-2.0
"""Replay and tamper checks with synthetic timing fields only."""

from copy import deepcopy
import unittest

import typed_projection_scan as scan


class ProjectionScan(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        groups, _, files = scan.fixture()
        cls.expected = {case: {mode: scan.oracle(groups, files, case, mode) for mode in scan.MODES}
                        for case in scan.CASES}
        trials = {}
        for case, replies in cls.expected.items():
            trials[case] = [
                [dict(mode=mode, elapsed_ns=1000000 if mode == "sel" else 500000,
                      **scan.counters(replies[mode])) for mode in scan.order(i)]
                for i in range(scan.PAIRS)]
        cls.data = dict(schema=1, files={name: scan.digest(raw) for name, raw in files.items()},
                        program_sha256="ab" * 32, trials=trials)

    def test_summary_checks_identical_records_and_different_page_extents(self):
        report = scan.render(self.data)
        self.assertIn("1.000 / 0.500", report)
        # Tail ordinals include all 2,048 rows in the skipped full pages.
        tail = self.expected["Binary tail"]["zsl"]
        self.assertEqual(tail[40:72], scan.words(2048, scan.MAX, 2049, 0))
        for case, expected_pages in zip(scan.CASES, (2, 1, 8, 9, 0), strict=True):
            strict, pruned = self.expected[case].values()
            self.assertEqual(strict[40:], pruned[40:])
            full, part = map(scan.counters, (strict, pruned))
            self.assertEqual(full["pages_read"], 9)
            self.assertEqual(part["pages_read"], expected_pages)
            self.assertEqual(full["scan_bytes"], part["scan_bytes"] + part["skipped_bytes"])
            self.assertEqual(part["output_bytes"], 40 + part["matched"] * 16 + part["value_bytes"])

    def test_rejects_modified_counts_results_and_durations(self):
        for key, value in [("elapsed_ns", 0), ("elapsed_ns", True), ("scan_bytes", 0),
                           ("skipped_bytes", 0), ("output_bytes", 0), ("value_bytes", 0),
                           ("pages_read", True), ("records_sha256", "00" * 32)]:
            data = deepcopy(self.data)
            data["trials"]["Binary tail"][0][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                scan.render(data)

    def test_rejects_changed_page_missing_pair_and_reversed_order(self):
        data = deepcopy(self.data)
        data["files"]["PAGE.8"] = "ee" * 32
        with self.assertRaises(ValueError):
            scan.render(data)
        data = deepcopy(self.data)
        pairs = data["trials"]["All binary values"]
        pairs[1].reverse()
        with self.assertRaises(ValueError):
            scan.render(data)
        pairs[1].reverse()
        pairs.pop()
        with self.assertRaises(ValueError):
            scan.render(data)
