# SPDX-License-Identifier: Apache-2.0
"""Replay delayed admission receipts without a server or a real clock."""

from copy import deepcopy
from hashlib import sha256
import struct
import unittest

import retry_load as load
import stress
import sustained
from test_journal64 import group
from test_row import checksum


PLAN = dict(server=3, client=1)


def hashes(run):
    replies = b"".join(stress.REPLY.pack(a["sequence"], a["high"])
                       for s in run["samples"] for a in s["attempts"])
    trace = stress.REPLY.pack(*run["dropped"]) + b"".join(struct.pack("<4Q", *e) for e in run["syncs"])
    run.update(reply_sha256=stress.digest(replies), trace_sha256=stress.digest(trace))


def fixture():
    samples, syncs = [], []
    journal = sha256()
    latest = [None] * 64
    size = 0
    start = 100
    for i in range(9):
        count = 16 if i < 8 else 1
        high = i * 16 + count
        entered = 51_000_000 + i * 3_000_000
        before = 1_000_000 if not i else entered
        records = []
        for slot in range(i * 16, high):
            key, version = slot % 64, slot // 64 + 1
            latest[key] = sustained.packet(key, version, slot + 1)
            records.append(latest[key])
            if slot == 128:
                continue
            sent = before - 100
            attempts = [dict(send_ns=sent, submitted_ns=sent+1, end_ns=entered + 100,
                             sequence=slot+1, high=high)]
            if slot == 16:
                attempts.insert(0, dict(send_ns=10, submitted_ns=20, end_ns=51_000_100,
                                        sequence=2**64 - 1, high=16))
            samples.append(dict(due_ns=slot // 64 * 10_000_000, attempts=attempts))
        encoded = group(i * 16 + 1, records)
        journal.update(encoded)
        size += len(encoded)
        syncs.append([start+before, start+entered, start+entered+1, size])
    body = struct.pack("<36Q", 0x31474243, 1, 65536, 1, *([0]*32))
    files = {"ACTIVE": stress.digest(body + struct.pack("<Q", checksum(body))),
             "j0000000000000001": journal.hexdigest()}
    masks = dict(server=[[3]], client=[[1]])
    run = dict(cap=16, delay_ms=50, waves=2, samples=samples, start_ns=start, syncs=syncs,
               files=files, restarted=files.copy(), retry=[129, 129], dropped=[129, 129], loss_busy=0,
               live=stress.digest(b"".join(latest)), rss=dict(rss_kib=4850, peak_kib=5000),
               masks_before=masks, masks_after=deepcopy(masks))
    hashes(run)
    run["metrics"] = load.verify(run, 16, 50, 2, PLAN)
    return run


class Retries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.run_data = fixture()

    def test_scheduled_latency_charges_busy_and_original_due(self):
        run = self.run_data
        stats = load.verify(run, 16, 50, 2, PLAN)
        self.assertEqual((stats["attempts"], stats["busy"], stats["unique_writes"]), (129, 1, 128))
        self.assertEqual(stats["commits"], 8)
        self.assertEqual(stats["scheduled"]["max_ns"], 62_000_100)
        self.assertEqual(stats["busy_latency"]["p99_ns"], 51_000_090)
        report = load.render(dict(profile="smoke", runs=[run]), "smoke", PLAN)
        self.assertIn("| 16 | 50 | 128 | 129 | 1 | 128 |", report)
        with self.assertRaises(ValueError):
            load.render(dict(profile="smoke", runs=[dict(run, metrics={})]), "smoke", PLAN)
        with self.assertRaises(ValueError):
            load.render(dict(profile="chunk", runs=[run]), "chunk", PLAN)

    def test_refusal_capacity_and_schedule_corruption(self):
        for slot, n, field, value in (
                (0, 0, "sequence", 0), (1, 0, "sequence", 1), (2, 0, "high", 15),
                (16, 0, "sequence", 0), (16, 0, "high", 15), (16, 0, "high", 32),
                (16, 1, "send_ns", 51_000_110), (16, 1, "sequence", 2**64-1),
                (64, 0, "send_ns", 10_000_000), (127, 0, "end_ns", 16_000_000_000)):
            run = deepcopy(self.run_data)
            run["samples"][slot]["attempts"][n][field] = value
            hashes(run)
            with self.subTest(slot=slot, n=n, field=field, value=value), self.assertRaises(ValueError):
                load.verify(run, 16, 50, 2, PLAN)

    def test_injected_stall_and_sync_order_even_with_new_digest(self):
        for row, field, change in ((0, 0, 1), (0, 2, 500), (1, 3, 1), (3, 3, 12020), (8, 3, -12020)):
            run = deepcopy(self.run_data)
            run["syncs"][row][field] += change
            hashes(run)
            with self.subTest(row=row, field=field), self.assertRaises(ValueError):
                load.verify(run, 16, 50, 2, PLAN)

    def test_recovery_and_digest_evidence(self):
        for key, value in (("cap", 32), ("delay_ms", 5), ("waves", 1), ("files", {}), ("restarted", {}),
                           ("live", ""), ("retry", [130, 130]), ("dropped", [0, 0]), ("loss_busy", -1),
                           ("trace_sha256", ""), ("reply_sha256", ""), ("masks_after", {})):
            with self.subTest(field=key), self.assertRaises(ValueError):
                load.verify(dict(self.run_data, **{key: value}), 16, 50, 2, PLAN)
