# SPDX-License-Identifier: Apache-2.0
"""Independent in-memory sessions and adversarial HTAP receipt replay."""

from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
import json
from threading import Lock
from time import sleep
import unittest

import htap


class Store:
    def __init__(self):
        self.rows = {k: (1, k % 32) for k in range(64)}
        self.lock = Lock()

    @contextmanager
    def connect(self):
        yield self

    def update(self, key, version, group):
        sleep(0.003)
        with self.lock:
            if self.rows[key][0] != version:
                raise ValueError("version conflict")
            self.rows[key] = (version + 1, group)

    def read(self, key):
        with self.lock:
            return self.rows[key]

    def groups(self):
        sleep(0.003)
        totals = Counter()
        with self.lock:
            for version, group in self.rows.values():
                totals[group] += version
        return totals.items()


class Concurrent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        samples, final = htap.measure("smoke", Store().connect)
        cls.raw = json.dumps(dict(
            engine="crankbase", profile="smoke", revision="a" * 40, compiler_sha="b" * 40,
            run_id="10", run_attempt="2", workload=htap.workload("smoke"), metadata=htap.CB_METADATA,
            samples=samples, final_groups=final, summary=htap.summarize("smoke", samples, final)))

    def test_resource_replay(self):
        data = json.loads(self.raw)
        stats = dict(version=data["revision"], initialization_ns=10, server_peak_rss_kib=25,
                     backend_peaks_kib={}, empty_bytes=0, before_bytes=200, after_bytes=300,
                     active_before_bytes=200, active_after_bytes=300,
                     **htap.resources.throughput(data["summary"]))
        data["resources"] = stats
        htap.replay(data)
        self.assertEqual(stats["successful_ops"], 56)
        for field, value in [("version", "bad"), ("server_peak_rss_kib", 0), ("empty_bytes", -1),
                             ("runtime_ns", 1), ("successful_ops", 57), ("successful_ops_per_second", 0),
                             ("active_after_bytes", 301), ("backend_peaks_kib", {"write": 5})]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                htap.replay(dict(data, resources=dict(stats, **{field: value})))
        data.update(engine="postgres", metadata={"version": "pg"})
        stats.update(version="pg", backend_peaks_kib=dict.fromkeys(htap.resources.STREAMS, 20))
        htap.replay(data)
        del stats["backend_peaks_kib"]["analytical"]
        with self.assertRaisesRegex(ValueError, "backend peaks"):
            htap.replay(data)

    def test_numeric_group_total(self):
        store = Store()
        store.groups = lambda: [(2, Decimal("9.00"))]
        self.assertEqual(json.dumps(htap.grouped(store)), "[[2, 9]]")
        store.groups = lambda: [(2, Decimal("9.01"))]
        with self.assertRaises(ValueError):
            htap.grouped(store)

    def test_roundtrip(self):
        summary = htap.replay(json.loads(self.raw))
        self.assertEqual(summary["verified"], 16)
        self.assertGreater(summary["triple_overlap_ns"], 0)
        self.assertGreater(summary["overlapping_analytical"], 0)
        self.assertEqual(summary["analytical"]["count"], 8)
        self.assertEqual(summary["write"]["count"], 16)
        self.assertEqual(htap.distribution(range(1, 101)),
                         dict(p50_ns=50, p95_ns=95, p99_ns=99, max_ns=100))

    def test_stale_immediate_read(self):
        store = Store()
        store.read = lambda key: (1, 31)
        with self.assertRaisesRegex(ValueError, "stale immediate read"):
            htap.measure("smoke", store.connect)

    def test_corrupt_evidence(self):
        for path in (("summary", "verified"), ("samples", "verify_read", 0, "observed", 0),
                     ("samples", "verify_write", 1, "change", 2),
                     ("samples", "verify_read", 0, "groups", 16, 1),
                     ("samples", "analytical", 0, "groups", 0, 0),
                     ("samples", "analytical", 0, "groups", 0, 1),
                     ("samples", "write", 5, "scheduled_ns"), ("workload", "keys"),
                     ("final_groups", 1, 1)):
            with self.subTest(path=path):
                data = json.loads(self.raw)
                item = data
                for field in path[:-1]:
                    item = item[field]
                item[path[-1]] += 1
                with self.assertRaises(ValueError):
                    htap.replay(data)

    def test_idle_time_is_not_overlap(self):
        data = json.loads(self.raw)
        latest = data["summary"]["elapsed_ns"]
        for i, read in enumerate(data["samples"]["analytical"]):
            read.update(send_ns=latest + 2*i, reply_ns=latest + 2*i + 1, groups=data["final_groups"])
        with self.assertRaisesRegex(ValueError, "no concurrent requests"):
            htap.replay(data)

    def test_valid_but_stale_snapshot(self):
        data = json.loads(self.raw)
        latest = data["summary"]["elapsed_ns"]
        data["samples"]["analytical"][-1].update(send_ns=latest + 1, reply_ns=latest + 2,
                                                 groups=[[g, 2] for g in range(32)])
        with self.assertRaisesRegex(ValueError, "snapshot"):
            htap.replay(data)

    def test_hosted_bounds_and_disjoint_keys(self):
        rows = htap.fixture("hosted")
        writes = list(htap.changes("hosted", False))
        checks = list(htap.changes("hosted", True))
        self.assertEqual(len(rows), 4096)
        self.assertLessEqual(len(rows) + len(writes) + len(checks), 65536)
        self.assertEqual({k for k, _, _ in checks}, {4095})
        self.assertNotIn(4095, {k for k, _, _ in writes})
        self.assertEqual(sum(htap.prefixes("hosted", False)[-1]), 2048 + 128)


if __name__ == "__main__":
    unittest.main()
