# SPDX-License-Identifier: Apache-2.0
"""Replay scheduled Hybrid intervals and independently pinned checkpoint outputs."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import hybrid_load as load


def receipt():
    values, packets, prefixes = load.fixture()
    log = b"".join(packets)
    last = load.WAVES + 1
    control = dict(initial=dict(start_ns=0, end_ns=10, rows=1), read=[], write=[], snapshots=[],
                   store={"HYBRID.WAL": load.record(log),
                          "HYBRID.MANIFEST": load.record(load.manifest(log, load.WIDTH, last, last))})
    for i in range(1, last):
        due = 10 + i * load.PERIOD_NS
        control["write"].append(dict(due_ns=due, start_ns=due + 10, end_ns=due + 100, rows=i + 1))
        control["read"].append(dict(due_ns=due, start_ns=due, end_ns=due + 120,
                                    rows=i, sha256=prefixes[i]))
    control["latency"] = load.distributions(control)
    background = deepcopy(control)
    due = control["write"][-1]["due_ns"]
    background["snapshots"] = [dict(due_ns=due, start_ns=due + 80, end_ns=due + 130, rows=last)]
    background["checkpoint"] = load.model(values, packets, last)
    background["restore"] = dict(bytes=last * load.ROW.size, sha256=prefixes[last])
    return {"control": control, "background": background}


class HybridLoad(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(load, "WAVES", 4))
        self.data = receipt()
        self.run = self.data["background"]

    def test_arrival_budget_includes_waiting(self):
        for delay, expected in ((14, "within"), (15, "at or above")):
            sample = self.run["write"][-1]
            sample.update(start_ns=sample["due_ns"] + 10 + delay, end_ns=sample["due_ns"] + 100 + delay)
            self.run["latency"] = load.distributions(self.run)
            self.assertIn(f"TCP append +{delay}.00% ({expected} budget)", load.render(self.data))
            self.assertEqual(self.run["latency"]["write"]["dispatch"]["p99_ns"], 90)

    def test_impossible_or_incorrect_snapshot(self):
        for key, value in (("rows", 4), ("sha256", "0" * 64), ("start_ns", self.run["write"][0]["end_ns"])):
            data = deepcopy(self.data)
            data["background"]["read"][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                load.render(data)

    def test_receipt_mutations(self):
        for mutate in (
            lambda r: r["snapshots"].clear(),
            lambda r: r["read"].pop(),
            lambda r: r["write"][0].update(due_ns=4),
            lambda r: r["write"][1].update(rows=1),
            lambda r: r["write"][0].update(start_ns=1),
            lambda r: r["snapshots"][0].update(rows=1),
            lambda r: r["latency"]["write"]["arrival"].update(max_ns=1),
            lambda r: r["store"]["HYBRID.WAL"].update(bytes=1),
            lambda r: r["checkpoint"].update(bytes=100),
            lambda r: r["restore"].update(sha256="0" * 64),
        ):
            data = deepcopy(self.data)
            mutate(data["background"])
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                load.render(data)
