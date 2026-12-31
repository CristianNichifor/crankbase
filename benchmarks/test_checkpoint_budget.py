# SPDX-License-Identifier: Apache-2.0
"""Check replay of checkpoint start spacing, missed slots and scheduled latency."""

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import checkpoint_budget as budget
from test_read_load import receipt as read_receipt


def receipt():
    reads = read_receipt()["trials"][0]
    rounds = []
    for order in budget.ORDERS:
        runs = []
        for mode in order:
            run = dict(mode=mode, reads=deepcopy(reads))
            if mode != "control":
                starts = [0, 40, 80] if mode == "paced" else [0, 25, 50, 75]
                run.update(checkpoint_bytes=3_060_088, restore_sha256=budget.load.restored_digest(),
                           checkpoints=[dict(start_ns=ms*1_000_000, end_ns=(ms+25)*1_000_000, rows=255)
                                        for ms in starts])
                run["metrics"] = budget.metrics(run, 100_000_000)
            runs.append(run)
        rounds.append(runs)
    return dict(profile="smoke", period_ns=5_000_000, checkpoint_period_ns=40_000_000, rounds=rounds)


class CheckpointBudget(unittest.TestCase):
    def test_skip_after_long_checkpoint_and_no_catch_up(self):
        # The first checkpoint runs 65 ms. A second launch at 65 ms precludes
        # a third one at 80 ms, even if the second ends after only 5 ms.
        with patch.object(budget, "perf_counter_ns", side_effect=[0, 65_000_000, 65_000_000, 70_000_000]), \
                patch.object(budget.subprocess, "check_output", return_value=b"255\n"):
            times = budget.paced(0, 100_000_000, ".", "checkpoint")
        run = receipt()["rounds"][0][-1]
        run["checkpoints"] = times
        self.assertEqual(budget.metrics(run, 100_000_000)["skipped_slots"], 1)
        times.append(dict(start_ns=80_000_000, end_ns=85_000_000, rows=255))
        with self.assertRaisesRegex(ValueError, "launch gap"):
            budget.metrics(run, 100_000_000)

    def test_wait_for_actual_minimum_start_gap(self):
        with patch.object(budget, "perf_counter_ns", side_effect=[0, 5, 6, 40_000_000, 70_000_000]), \
                patch.object(budget.subprocess, "check_output", return_value=b"255\n"), \
                patch.object(budget, "sleep") as pause:
            times = budget.paced(0, 60_000_000, ".", "checkpoint")
        pause.assert_called_once_with(39_999_994 / 1e9)
        self.assertEqual(times[1]["start_ns"], 40_000_000)

    def test_drain_and_strict_threshold_in_both_orders(self):
        data = json.loads(json.dumps(receipt()))
        for run, delta in ((data["rounds"][0][2], 149_999), (data["rounds"][1][0], 150_000)):
            self.assertEqual(run["metrics"]["drain_ns"], 5_000_000)
            reads = run["reads"]
            reads["streams"][0][0]["end_ns"] += delta
            reads.update(budget.load.evidence(reads["warmup"], reads["streams"]))
        text = budget.render(data, "smoke")
        self.assertIn("1 | paced | 200.0 | 1.150 | <+15.00% | Yes | 3 | 2 | 3 | 0", text)
        self.assertIn("2 | paced | 200.0 | 1.150 | +15.00% | No | 3 | 2 | 3 | 0", text)

    def test_reject_incomplete_or_altered_data(self):
        for mutate in (lambda d: d["rounds"].pop(),
                       lambda d: d["rounds"][0].reverse(),
                       lambda d: d["rounds"][0][0].update(checkpoints=[]),
                       lambda d: d["rounds"][0][1].update(checkpoint_bytes=88),
                       lambda d: d["rounds"][0][1].update(restore_sha256="0"*64),
                       lambda d: d["rounds"][0][2]["metrics"].update(skipped_slots=1),
                       lambda d: d["rounds"][0][2]["checkpoints"].pop(),
                       lambda d: d["rounds"][0][2]["checkpoints"][1].update(start_ns=39_999_999),
                       lambda d: d["rounds"][0][2]["checkpoints"][1].update(rows=256),
                       lambda d: d["rounds"][1][1]["reads"]["streams"][0][0].update(reply="bad"),
                       lambda d: d.update(checkpoint_period_ns=1)):
            data = receipt()
            mutate(data)
            with self.assertRaises(ValueError):
                budget.render(data, "smoke")
