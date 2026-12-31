# SPDX-License-Identifier: Apache-2.0
"""Check Hybrid load receipts against independent packet and group fixtures."""

import copy
import hashlib
import struct
import unittest
from unittest.mock import patch

from test_hybrid import batch, manifest
import stress


def epoch():
    # Two peers and two commits. The second peer reaches the server first.
    samples = []
    wal = bytearray()
    replies = bytearray()
    for seq, token in enumerate((2, 1, 3, 4), 1):
        wal.extend(batch(seq, [[token, *range(1, 1500)]]))
    for i, seq in enumerate((2, 1, 3, 4)):
        due = i // 2 * stress.PERIOD
        high = 2 if seq <= 2 else 4
        replies.extend(struct.pack("<QQ", seq, high))
        samples.append(dict(sequence=seq, high=high, due_ns=due,
                            send_ns=due + i, submitted_ns=due + 100, end_ns=due + 500,
                            outq_bytes=100))
    return dict(samples=samples, reply_sha256=hashlib.sha256(replies).hexdigest(),
                wal_sha256=hashlib.sha256(wal).hexdigest(),
                manifest_sha256=hashlib.sha256(manifest(wal, 1500, 4, 4)).hexdigest(),
                overflow=dict(rejected_token=5, retry_token=2, retry_ack=struct.pack("<QQ", 1, 4).hex()),
                memory=[dict(peak_kib=300, rss_kib=250) for _ in range(3)])


@patch.object(stress, "ROWS", 4)
class HybridStress(unittest.TestCase):
    def test_driver_lag_and_drain(self):
        data = epoch()
        for sample in data["samples"][2:]:
            sample.update(send_ns=12_000_000, submitted_ns=13_000_000, end_ns=14_000_000)
        m = stress.metrics([data], 2, stress.PERIOD)
        self.assertEqual(m["replies_per_second"], 4e9 / 14_000_000)
        self.assertEqual(m["max_send_lag_ns"], 8_000_000)
        self.assertEqual(m["latency"]["p999_ns"], 10_000_000)
        self.assertEqual(m["late_6ms"], 2)
        self.assertEqual(m["group_commit_avg_batch_size"], 2)

    def test_wrong_order_group_size_schedule_and_socket_queue(self):
        original = epoch()
        for field, value in (("sequence", 1), ("high", 3), ("end_ns", 90), ("due_ns", 10),
                             ("send_ns", -1), ("submitted_ns", 700), ("outq_bytes", -1)):
            data = copy.deepcopy(original)
            data["samples"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                stress.verify_epoch(data, 2, stress.PERIOD)

    def test_digests_samples_and_capacity_probe(self):
        original = epoch()
        for field in ("reply_sha256", "manifest_sha256", "wal_sha256", "samples", "memory", "overflow"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                stress.verify_epoch(dict(original, **{field: ""}), 2, stress.PERIOD)

    @patch.object(stress, "MODES", ((2, stress.PERIOD),))
    def test_replay_recomputes_reported_metrics(self):
        epochs = [epoch()]
        metrics = stress.metrics(epochs, 2, stress.PERIOD)
        run = dict(clients=2, period_ns=stress.PERIOD, epochs=epochs, metrics=metrics)
        data = dict(profile="smoke", heap_limit_bytes=8 * 1024**2, runs=[run])
        self.assertIn("Met", stress.render(data, "smoke"))
        metrics["latency"]["p99_ns"] = 1
        with self.assertRaises(ValueError):
            stress.render(data, "smoke")
