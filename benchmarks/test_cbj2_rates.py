# SPDX-License-Identifier: Apache-2.0
"""Replay synthetic CBJ2 traces without running native timing experiments."""

from copy import deepcopy
from hashlib import sha256
import struct
import unittest
from unittest.mock import patch

import cbj2_rates as rates
from test_journal64 import group
from test_journal_load import paired_run
import stress
import sustained


def sample(period, arrival="burst"):
    run = paired_run("CBJ2")
    observed = run["observation"]
    observed["cpu_masks"] = dict(server=[[0]], client=[[1]])
    for entry in observed["samples"][2:]:
        for field in ("due_ns", "send_ns", "submitted_ns", "end_ns"):
            entry[field] += period - sustained.PERIOD
    if arrival == "staggered":
        for i, entry in enumerate(observed["samples"]):
            # Two peers share a commit, with the first in flight until the
            # second has submitted its request half a period later.
            for field in ("due_ns", "send_ns", "submitted_ns"):
                entry[field] += (i % 2) * (period // 2)
            entry["end_ns"] += period // 2
    observed["metrics"], _ = rates.journal.journal_metrics(observed, 2, period=period,
                                                         staggered=arrival == "staggered")
    run.update(period_ns=period, diagnostics=rates.diagnostics(observed, period))
    return run


class DurableRates(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(rates.journal, "PEERS", 2))
        self.enterContext(patch.object(rates, "WAVES", 2))
        self.enterContext(patch.object(rates, "PAIR_WAVES", 2))
        self.enterContext(patch.object(rates, "SYNC_WAVES", 2))
        self.plan = dict(server=0, client=1, worker=2, available=[0, 1, 2],
                         siblings={"0": "0", "1": "1", "2": "2"})

    def control(self):
        return dict(placement=self.plan,
                    pairs=[dict(sample(rates.PAIR_PERIOD, mode), arrival=mode) for mode in rates.ARRIVALS])

    def test_staggered_trace_and_order_are_required(self):
        data = self.control()
        self.assertIn("staggered", rates.control(data))
        burst, spaced = data["pairs"][:2]
        self.assertEqual(spaced["diagnostics"]["send_gap_p50_ns"], 5_000_000)
        self.assertEqual(spaced["diagnostics"]["peak_due_unsubmitted"], 1)
        self.assertEqual(burst["diagnostics"]["peak_due_unsubmitted"], 2)
        for mutate in (lambda pairs: pairs.pop(),
                       lambda pairs: pairs[1].update(arrival="burst"),
                       lambda pairs: pairs[1].update(pairs[0], arrival="staggered"),
                       lambda pairs: pairs[1]["diagnostics"].update(send_gap_p50_ns=0),
                       lambda pairs: pairs[1]["observation"]["samples"][1].update(due_ns=0),
                       lambda pairs: pairs[1].update(reopened="")):
            changed = deepcopy(data)
            mutate(changed["pairs"])
            with self.assertRaises(ValueError):
                rates.control(changed)

    def test_same_per_peer_schedule(self):
        period = 10_000_000
        for slot in range(4096):
            wave, key = divmod(slot, 64)
            self.assertEqual(stress.due_time(slot, 64, period, False), wave * period)
            self.assertEqual(stress.due_time(slot, 64, period, True), wave * period + key * 156_250)

    def barriers(self):
        frames = [struct.pack("<4sHHIQ1500Q", b"CBU1", 1500, 0, 1, i+1, i % 2, i//2+1, *range(2, 1500))
                  for i in range(6)]
        image = b"".join(group(i, [frame]) for i, frame in enumerate(frames, 1))
        replies = b"".join(struct.pack("<QQ", i, i) for i in range(1, 7)) + struct.pack("<4Q", 5, 6, 6, 6)
        files = {"JOURNAL": sha256(image).hexdigest()}
        runs = []
        for mode, other in (("full", "data"), ("data", "full"), ("data", "full"), ("full", "data")):
            samples = [1_000, 2_000, 3_000, 4_000]
            runs.append(dict(mode=mode, restart=other, cpu_masks=dict(server=[[0]], client=[[1]]),
                             before=files.copy(), after=files.copy(), recovery=f"6\n6\n{len(image)}\n0\n",
                             replies_sha256=sha256(replies).hexdigest(), roundtrip_ns=samples,
                             latency=rates.latency.describe(samples)))
        return dict(sync_runs=runs, writer_sha256=dict(full="a"*64, data="b"*64))

    def test_sync_pair_requires_exact_journal_and_cross_restart(self):
        data = dict(self.barriers(), placement=self.plan)
        self.assertIn("72,384 bytes", rates.sync_control(data))
        for mutate in (lambda d: d["writer_sha256"].update(data="a"*64),
                       lambda d: d["sync_runs"].pop(),
                       lambda d: d["sync_runs"][0].update(mode="data"),
                       lambda d: d["sync_runs"][1].update(restart="data"),
                       lambda d: d["sync_runs"][0]["before"].update(JOURNAL="a"*64),
                       lambda d: d["sync_runs"][1]["after"].update(JOURNAL="a"*64),
                       lambda d: d["sync_runs"][1].update(replies_sha256="b"*64),
                       lambda d: d["sync_runs"][2].update(recovery=""),
                       lambda d: d["sync_runs"][3]["latency"].update(p99_ns=1),
                       lambda d: d["sync_runs"][2]["roundtrip_ns"].pop(),
                       lambda d: d["sync_runs"][0]["cpu_masks"].update(server=[[1]])):
            changed = deepcopy(data)
            mutate(changed)
            with self.assertRaises(ValueError):
                rates.sync_control(changed)

    def test_sweep_replay_requires_both_orders_and_durable_evidence(self):
        order = rates.schedule()
        self.assertEqual(order, (40_000_000, 20_000_000, 10_000_000, 5_000_000,
                                 5_000_000, 10_000_000, 20_000_000, 40_000_000))
        data = dict(self.control(), schema=3, runs=[sample(p) for p in order], **self.barriers())
        summary = rates.render(data)
        self.assertIn("distinct physical cores reported", summary)
        self.assertIn("| 50 | 50 |", summary)
        for change in (lambda r: r["runs"].pop(),
                       lambda r: r["runs"].insert(0, r["runs"].pop(1)),
                       lambda r: r["runs"][0].update(period_ns=10_000_000),
                       lambda r: r["runs"][0]["diagnostics"].update(peak_due_unsubmitted=0),
                       lambda r: r["runs"][0]["observation"]["samples"][2].update(due_ns=1),
                       lambda r: r["runs"][0]["observation"]["cpu_masks"].update(server=[[1]]),
                       lambda r: r["runs"][0]["after"].update(JOURNAL="a"*64),
                       lambda r: r["runs"][0].update(reopened="")):
            bad = deepcopy(data)
            change(bad)
            with self.assertRaises(ValueError):
                rates.render(bad)

    def test_driver_stall_is_distinct_from_ack_wait(self):
        period = sustained.PERIOD
        run = sample(period)
        obs = run["observation"]
        for entry in obs["samples"]:
            start = 3*period + (200 if entry["due_ns"] else 0)
            entry.update(send_ns=start, submitted_ns=start+100, end_ns=4*period+entry["due_ns"])
        metrics, _ = rates.journal.journal_metrics(obs, 2, period=period)
        diag = rates.diagnostics(obs, period)
        self.assertEqual(metrics["latency"]["p99_ns"], 4*period)
        self.assertEqual(diag["send_lag_p99_ns"], 3*period)
        self.assertEqual(diag["split"]["response"]["p99_ns"], 2*period-200)
        self.assertEqual(diag["submitted_to_reply"]["p99_ns"], 2*period-300)
        self.assertEqual(diag["peak_due_unsubmitted"], 4)
        self.assertEqual(diag["submitted_before_deadline"], 0)
        self.assertEqual(diag["replies_before_deadline"], 0)
        self.assertEqual(diag["backlog"]["submitted_peak"], 4)

    def test_single_cpu_cannot_claim_separation(self):
        plan = dict(server=0, client=0, worker=0, available=[0], siblings={"0": "0"})
        with self.assertRaisesRegex(ValueError, "distinct driver"):
            rates.placement(plan)
        combined = dict(server=0, client=1, worker=1, available=[0, 1],
                        siblings={"0": "0-1", "1": "0-1"})
        self.assertIn("shared physical core", rates.placement(combined))
