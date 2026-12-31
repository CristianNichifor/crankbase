# SPDX-License-Identifier: Apache-2.0
"""Replay assigned CBJ2 groups, matched control order and retries across restarts."""

from copy import deepcopy
from hashlib import sha256
import struct
import unittest
from unittest.mock import patch

import journal_load as load
import sustained
from test_journal64 import group
from test_row import checksum
from test_sustained import fixture


def paired_run(version):
    trial = fixture()
    trial["cpu_masks"] = dict(server=[[1]], client=[[0]])
    if version == "CBJ2":
        # The first wave commits in reverse socket order.
        rows = [struct.pack("<4sHHIQ1500Q", b"CBU1", 1500, 0, 1, i, key, v, *range(2, 1500))
                for i, (key, v) in enumerate(((1, 1), (0, 1), (0, 2), (1, 2)), 1)]
        first, second = group(1, rows[:2]), group(3, rows[2:])
        wal = first + second
        ancestry = checksum(first[:24] + first[-20:] + second[:24] + second[-20:])
        files = {"JOURNAL": sha256(wal).hexdigest()}
        trial.update(journal_bytes=len(wal), recovery=f"2\n4\n{len(wal)}\n0\n")
        trial["metrics"], _ = load.journal_metrics(trial, 2)
    else:
        files = {"VERSIONS.WAL": trial["wal_sha256"], "VERSIONS.MANIFEST": trial["manifest_sha256"]}
        trial["metrics"] = sustained.metrics(trial, 2, 2)
    return dict(version=version, observation=trial, reopened=struct.pack("<4Q", 3, 4, 4, 4).hex(),
                before=files, after=files.copy(), reopened_busy=None,
                ancestry_digest=ancestry if version == "CBJ2" else None)


class LiveJournal(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(load, "PEERS", 2))
        self.enterContext(patch.dict(load.WAVES, smoke=2))
        self.enterContext(patch.object(sustained, "waves", return_value=2))
        self.plan = dict(server=1, client=0)
        self.receipt = dict(profile="smoke", period_ns=10_000_000,
                            runs=[paired_run(version) for version in load.ORDER], endurance=paired_run("CBJ2"))

    def test_matched_order_and_schedules(self):
        self.assertEqual(load.ORDER, ("CVM1", "CBJ2", "CBJ2", "CVM1"))
        self.assertIn("CBJ2 | 200 |", load.render(self.receipt, "smoke", self.plan))
        for mutate in (lambda d: d["runs"].pop(), lambda d: d.update(period_ns=20_000_000),
                       lambda d: d["runs"][0].update(version="CBJ2"),
                       lambda d: d["runs"][0]["after"].update(extra="")):
            changed = deepcopy(self.receipt)
            mutate(changed)
            with self.assertRaises(ValueError):
                load.render(changed, "smoke", self.plan)

    def test_reject_tampered_groups_recovery_and_retry(self):
        for mutate in (lambda r: r.update(reopened=""),
                       lambda r: r["before"].update(JOURNAL=""),
                       lambda r: r["after"].update(JOURNAL=""),
                       lambda r: r.update(before={"JOURNAL": "a"*64}, after={"JOURNAL": "a"*64}),
                       lambda r: r["observation"].update(journal_bytes=4*12020+80),
                       lambda r: r["observation"].update(recovery="2\n4\n48168\n1\n"),
                       lambda r: r["observation"].update(retry=""),
                       lambda r: r["observation"].update(client_nodelay=[True, 1]),
                       lambda r: r["observation"]["cpu_masks"].update(server=[[0]]),
                       lambda r: r["observation"]["samples"][0].update(high=3),
                       lambda r: r["observation"]["samples"][1].update(sequence=2),
                       lambda r: r["observation"]["samples"][2].update(due_ns=0),
                       lambda r: r["observation"]["metrics"].update(replies_per_second=999)):
            changed = deepcopy(self.receipt)
            mutate(changed["runs"][1])
            with self.assertRaises(ValueError):
                load.render(changed, "smoke", self.plan)

    def test_endurance_rejects_mismatched_store_or_retries(self):
        for mutate in (lambda r: r.update(version="CVM1"),
                       lambda r: r["observation"].update(waves=3),
                       lambda r: r.update(ancestry_digest=0),
                       lambda r: r["observation"].update(busy=""),
                       lambda r: r["observation"].update(retry=""),
                       lambda r: r["after"].update(JOURNAL="a"*64),
                       lambda r: r.update(reopened=""),
                       lambda r: r.update(reopened_busy=""),
                       lambda r: r["observation"]["metrics"].update(elapsed_ns=1)):
            changed = deepcopy(self.receipt)
            mutate(changed["endurance"])
            with self.assertRaises(ValueError):
                load.render(changed, "smoke", self.plan)

    @patch.object(sustained, "LIMIT", 4)
    def test_requires_capacity_probe_at_limit_and_after_reopen(self):
        run = self.receipt["endurance"]
        with self.assertRaises(ValueError):
            load.endurance_report(run, "chunk", self.plan)
        run["observation"]["busy"] = struct.pack("<QQ", 0, 4).hex()
        with self.assertRaises(ValueError):
            load.endurance_report(run, "chunk", self.plan)
        run["reopened_busy"] = run["observation"]["busy"]
        report = "\n".join(load.endurance_report(run, "chunk", self.plan))
        self.assertIn("capacity before and after restart", report)
        self.assertIn("4 | 0.020 | 200 |", report)
