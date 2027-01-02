# SPDX-License-Identifier: Apache-2.0
"""Replay-only tests with synthetic durations. No engine timing occurs here."""

from copy import deepcopy
import unittest

import typed_predicates as trial


class TypedPredicates(unittest.TestCase):
    def setUp(self):
        page, _, answers = trial.fixture()
        trials = {}
        for case, field in trial.CASES.items():
            checksum = trial.digest(answers[field] * trial.CYCLES)
            trials[case] = [[dict(mode=mode, elapsed_ns=1000 if mode == "direct" else 2000,
                                  result_sha256=checksum) for mode in trial.order(index)]
                            for index in range(trial.PAIRS)]
        self.data = dict(schema=1, rows=trial.ROWS, queries=4 * trial.CYCLES, trials=trials,
                         page_bytes=len(page), page_sha256=trial.digest(page), program_sha256="ab" * 32)

    def test_summary_recomputes_oracle_and_ratio(self):
        self.assertEqual(trial.render(self.data).count("2.000×"), 3)
        page, _, _ = trial.fixture()
        blocks = trial.page_blocks(page, 4)
        self.assertEqual(blocks[0][64:66], bytes([1, 2]))
        self.assertEqual(blocks[1][64], 1)
        self.assertEqual(blocks[3][64:66], bytes([0, 10]))

    def test_rejects_bad_page_and_missing_pair(self):
        for key in ["page_sha256", "page_bytes", "queries"]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                trial.render({**self.data, key: 0})
        self.data["trials"]["delta range"].pop()
        with self.assertRaises(ValueError):
            trial.render(self.data)

    def test_rejects_mismatched_results_timing_or_order(self):
        for key, value in [("mode", "decode"), ("elapsed_ns", 0), ("elapsed_ns", True),
                           ("result_sha256", "00" * 32)]:
            data = deepcopy(self.data)
            data["trials"]["dictionary equality"][0][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                trial.render(data)
