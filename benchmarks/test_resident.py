# SPDX-License-Identifier: Apache-2.0
"""Recheck the writer baseline and the paired resident report."""

import json
from pathlib import Path
import unittest

import resident
import writers


class ResidentTests(unittest.TestCase):
    def test_baseline(self):
        path = Path(__file__).resolve().parents[1] / "docs/evidence/writers-6420e45.json"
        data = json.loads(path.read_bytes())
        self.assertEqual(data["engine"]["commit"], "6420e458954557c874802313574604704eb3b604")
        self.assertIn("128 frames in 9 commits", writers.render(data))

    def test_ack_and_latency_controls(self):
        def write(size):
            return {"size": size, "ack_ns": [500000] * (128 // size),
                    "replies": [(i // size + 1) * size for i in range(128)], "store": {"id": 1}}
        projections = {"cli_ns": [4000000] * 36, "tcp_ns": [1000000] * 36, "control_ns": [2000000] * 36,
                       "answer": resident.projected(257, 1499).decode(), "start_to_first_ns": 8000000}
        data = {"profile": "smoke", "wide": {"ack_ns": [900000] * 37, "wal_bytes": 37 * 12020},
                "writes": [write(1), write(4)], "projections": projections}
        result = resident.render(data)
        self.assertIn("| Loopback · same CRC as CLI | 36 | 2.000", result)
        self.assertIn("32 commits", result)
        for obj, key, wrong in ((projections, "answer", ""), (projections, "tcp_ns", [1]),
                                (projections["control_ns"], 0, 0), (data["writes"][1], "replies", [128] * 128),
                                (data["writes"][0], "store", {"id": 2})):
            original = obj[key]
            obj[key] = wrong
            with self.assertRaises(ValueError):
                resident.render(data)
            obj[key] = original

    def test_quantiles(self):
        self.assertEqual(resident.stats([i * 1000000 for i in range(36, 0, -1)]), [18, 35, 36])
