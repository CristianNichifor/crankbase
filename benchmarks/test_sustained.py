# SPDX-License-Identifier: Apache-2.0
"""Replay versioned write trials from independent frame and manifest fixtures."""

from copy import deepcopy
from hashlib import sha256
import struct
import unittest
from unittest.mock import patch

import sustained
from test_row import checksum


def fixture():
    # Key one goes first in the first group. Key zero goes first in the second.
    wal = bytearray()
    last = {}
    for sequence, (key, version) in enumerate(((1, 1), (0, 1), (0, 2), (1, 2)), 1):
        row = struct.pack("<4sHHIQ1500Q", b"CBU1", 1500, 0, 1, sequence, key, version, *range(2, 1500))
        wal.extend(row)
        last[key] = row
    head = struct.pack("<7Q", 0x314D5643, 1, len(wal), 1500, 4, 64, checksum(wal))
    head += struct.pack("<Q", checksum(head))
    replies = bytearray()
    samples = []
    for slot, sequence in enumerate((2, 1, 3, 4)):
        due = slot // 2 * 10_000_000
        high = 2 if slot < 2 else 4
        replies.extend(struct.pack("<QQ", sequence, high))
        samples.append(dict(due_ns=due, send_ns=due+100, submitted_ns=due+150, end_ns=due+500,
                            sequence=sequence, high=high, outq_bytes=100))
    return dict(clients=2, waves=2, client_nodelay=[1, 1], samples=samples, reply_sha256=sha256(replies).hexdigest(),
                busy=None, retry=struct.pack("<QQ", 3, 4).hex(),
                memory_after=[1, 4], memory=[dict(rss_kib=i, peak_kib=i) for i in (100, 200)],
                manifest=head.hex(), manifest_sha256=sha256(head).hexdigest(), wal_bytes=len(wal),
                wal_sha256=sha256(wal).hexdigest(), current_sha256=sha256(last[0] + last[1]).hexdigest())


class Sustained(unittest.TestCase):
    def test_schedule_and_capacity(self):
        self.assertEqual([n * sustained.waves("chunk", n) for n in (16, 32, 64)], [4096, 8192, 65536])
        data = fixture()
        with patch.object(sustained, "LIMIT", 4):
            with self.assertRaises(ValueError):
                sustained.metrics(data, 2, 2)
            data["busy"] = struct.pack("<QQ", 0, 4).hex()
            result = sustained.metrics(data, 2, 2)
            self.assertEqual(result["inserts"], 2)
            self.assertEqual(result["updates"], 2)
            self.assertEqual(result["group_sizes"], [2, 2])
            self.assertEqual(result["replies_per_second"], 200)
            data["retry"] = struct.pack("<QQ", 4, 4).hex()
            with self.assertRaises(ValueError):
                sustained.metrics(data, 2, 2)

    def test_rejects_mismatched_store_or_group(self):
        data = fixture()
        for key in ("reply_sha256", "wal_sha256", "current_sha256", "manifest_sha256", "manifest",
                    "wal_bytes", "memory_after", "retry", "busy"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                sustained.metrics(dict(data, **{key: ""}), 2, 2)
        for key, value in (("sequence", 1), ("high", 4), ("due_ns", 1), ("end_ns", 99)):
            changed = deepcopy(data)
            changed["samples"][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                sustained.metrics(changed, 2, 2)
        head = bytearray.fromhex(data["manifest"])
        head[-1] ^= 1
        with self.assertRaises(ValueError):
            sustained.metrics(dict(data, manifest=head.hex(), manifest_sha256=sha256(head).hexdigest()), 2, 2)

    @patch.object(sustained, "CLIENTS", (2,))
    @patch.object(sustained, "waves", return_value=2)
    def test_driver_lag_and_drain_are_counted(self, _waves):
        data = fixture()
        for sample in data["samples"][2:]:
            sample.update(send_ns=20_000_000, submitted_ns=20_000_100, end_ns=25_000_000)
        result = data["metrics"] = sustained.metrics(data, 2, 2)
        self.assertEqual(result["latency"]["p99_ns"], 15_000_000)
        self.assertEqual(result["max_send_lag_ns"], 10_000_000)
        self.assertEqual(result["replies_per_second"], 160)
        receipt = dict(profile="smoke", period_ns=10_000_000, heap_limit_bytes=8*1024**2, runs=[data])
        self.assertIn("Missed", sustained.render(receipt, "smoke"))
        data["metrics"]["latency"]["p99_ns"] = 1
        with self.assertRaises(ValueError):
            sustained.render(receipt, "smoke")
