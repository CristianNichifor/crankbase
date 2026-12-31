# SPDX-License-Identifier: Apache-2.0
"""Reject unverifiable timing decompositions even when committed files are valid."""

from copy import deepcopy
from hashlib import sha256
import unittest
from unittest.mock import patch

import commit_timing as timing
import sustained
from test_sustained import fixture


def encoded(trace):
    return "".join(f"{row[key]}\n" for row in trace for key in timing.FIELDS).encode()


def probe():
    run = fixture()
    run["metrics"] = sustained.metrics(run, 2, 2)
    run["trace"] = [
        dict(sequence=i, high=2 if i <= 2 else 4, queue_wait_ns=q, prepare_ns=10, wal_write_ns=20,
             fsync_ns=30, publish_ns=40, total_ns=q+100, stage_ns=5, digest_ns=8, replace_ns=35)
        for i, q in enumerate((50, 20, 40, 10), 1)
    ]
    run["trace_sha256"] = sha256(encoded(run["trace"])).hexdigest()
    return run


def receipt():
    timed = probe()
    control = fixture()
    control["metrics"] = sustained.metrics(control, 2, 2)
    pairs = [dict(clients=2, order=list(order), probe=deepcopy(timed), control=deepcopy(control))
             for order in timing.ORDERS]
    trial = dict(pairs=pairs, metrics=timing.pair_metrics(pairs, 2, 2))
    return dict(profile="smoke", waves=2, period_ns=10_000_000, trials=[trial])


class CommitTiming(unittest.TestCase):
    def test_trace_framing(self):
        records = probe()["trace"]
        raw = encoded(records)
        self.assertEqual(timing.parse(raw, 4), records)
        for bad in (raw[:-1], raw + raw, raw + b"\n", b"0" + raw, b"-" + raw, b" " + raw, b"0\n" + raw[2:]):
            with self.assertRaises(ValueError):
                timing.parse(bad, 4)

    def test_totals_and_identity(self):
        data = probe()
        timing.validate_trace(data)
        for field, value in (("sequence", 2), ("high", 1), ("queue_wait_ns", 1), ("fsync_ns", 0),
                             ("wal_write_ns", -1), ("prepare_ns", True), ("stage_ns", 51), ("digest_ns", 11), ("replace_ns", 41), ("total_ns", 151)):
            altered = deepcopy(data)
            altered["trace"][0][field] = value
            altered["trace_sha256"] = sha256(encoded(altered["trace"])).hexdigest()
            with self.subTest(field=field), self.assertRaises(ValueError):
                timing.validate_trace(altered)
        with self.assertRaisesRegex(ValueError, "digest"):
            timing.validate_trace(dict(data, trace_sha256=""))

    def test_impossible_group_timing(self):
        for changes, cause in ((dict(wal_write_ns=21, total_ns=121), "within"),
                               (dict(queue_wait_ns=60, total_ns=160), "within"),
                               (dict(queue_wait_ns=350, total_ns=450), "windows")):
            data = probe()
            data["trace"][0 if cause == "windows" else 1].update(changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, cause):
                timing.validate_trace(data)
        data = probe()
        # Each duration fits its own TCP round trip, but the second member
        # cannot start after the entire group has already been acknowledged.
        data["samples"][0]["send_ns"] = 300
        data["samples"][1]["end_ns"] = 400
        with self.assertRaisesRegex(ValueError, "windows"):
            timing.validate_trace(data)

    @patch.object(sustained, "CLIENTS", (2,))
    @patch.dict(timing.WAVES, smoke=2)
    def test_replay_counts_shares_and_complementary_orders(self):
        data = receipt()
        result = data["trials"][0]["metrics"]
        self.assertEqual(result["stages"]["commit_ns"]["p50_ns"], 100)
        self.assertEqual(result["stages"]["stage_ns"]["p50_ns"], 5)
        self.assertEqual(result["requests"], 8)
        self.assertEqual(result["commits"], 4)
        self.assertEqual(result["shares"]["fsync_ns"], 8 * 30)
        self.assertEqual(result["shares"]["driver_ns"], 800)
        self.assertEqual(result["shares"]["outside_ns"], 8 * 270)
        self.assertEqual(sum(result["shares"].values()), 4000)
        self.assertIn("fsync_ns", timing.render(data, "smoke"))
        for change in (lambda trial: trial["pairs"][0]["order"].reverse(),
                       lambda trial: trial["pairs"][0]["probe"]["trace"].pop(),
                       lambda trial: trial["pairs"][1]["control"].update(wal_sha256=""),
                       lambda trial: trial["metrics"]["shares"].update(outside_ns=0)):
            altered = deepcopy(data)
            change(altered["trials"][0])
            with self.assertRaises(ValueError):
                timing.render(altered, "smoke")
