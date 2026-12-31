# SPDX-License-Identifier: Apache-2.0
"""Check cap comparison order, each observed group and the underlying store."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import caps
import sustained
from test_sustained import fixture


class PublicationCaps(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sustained, "CLIENTS", (2,)))
        self.enterContext(patch.dict(caps.WAVES, smoke=2))
        observation = fixture()
        observation["metrics"] = sustained.metrics(observation, 2, 2)
        self.data = dict(profile="smoke", period_ns=sustained.PERIOD, runs=[
            dict(variant=name, observation=deepcopy(observation))
            for _, order in caps.plan() for name in order])

    def test_rotated_positions_and_missing_run(self):
        orders = [order for _, order in caps.plan()]
        self.assertEqual(len(orders), 4)
        for position in zip(*orders, strict=True):
            self.assertCountEqual(position, ("updates", "cap8", "cap16", "deferred"))
        self.assertIn("0/4", caps.render(self.data, "smoke"))
        runs = self.data["runs"]
        runs[0], runs[1] = runs[1], runs[0]
        with self.assertRaisesRegex(ValueError, "order"):
            caps.render(self.data, "smoke")
        runs[0], runs[1] = runs[1], runs[0]
        runs.pop()
        with self.assertRaises(ValueError):
            caps.render(self.data, "smoke")

    def test_valid_durable_group_exceeding_limit(self):
        with patch.dict(caps.LIMITS, cap8=1), self.assertRaisesRegex(ValueError, "exceeds cap"):
            caps.render(self.data, "smoke")

    def test_reject_tampered_measurements(self):
        for key in ("metrics", "wal_sha256", "reply_sha256"):
            data = deepcopy(self.data)
            data["runs"][-1]["observation"][key] = {}
            with self.subTest(key=key), self.assertRaises(ValueError):
                caps.render(data, "smoke")
        with self.assertRaises(ValueError):
            caps.render(dict(self.data, period_ns=1), "smoke")

    def test_source_drift_stops_isolated_build(self):
        with TemporaryDirectory() as work:
            source = Path(work) / "transport.crk"
            source.write_text("// No expected event loop")
            with self.assertRaises(ValueError):
                caps.split_turn(source, 8)
