# SPDX-License-Identifier: Apache-2.0
"""Check latency accounting, durable group boundaries and release of CPU masks."""

import os
import unittest

import latency
import service


class Service(unittest.TestCase):
    def test_histogram_and_nearest_rank(self):
        times = list(range(1, 1001))
        metrics = latency.describe(times)
        self.assertEqual([metrics[key] for key in ("p50_ns", "p95_ns", "p99_ns", "p999_ns", "max_ns")],
                         [500, 950, 990, 999, 1000])
        times = [100_000, 100_001, 6_000_000, 100_000_001]
        buckets = latency.describe(times)["buckets"]
        self.assertEqual(sum(buckets.values()), len(times))
        for key in ("100000", "250000", "6000000", "overflow"):
            self.assertEqual(buckets[key], 1)
        for values in ([], [0], [1, False], [-1, 1]):
            with self.assertRaises(ValueError):
                latency.describe(values)

    def test_cpu_placement_restored_on_error(self):
        plan = latency.placement()
        original = os.sched_getaffinity(0)
        with self.assertRaises(RuntimeError), latency.pinned(plan):
            self.assertEqual(os.sched_getaffinity(0), {plan["client"]})
            with latency.launching():
                self.assertEqual(os.sched_getaffinity(0), {plan["server"]})
                raise RuntimeError("launch failed")
        self.assertEqual(os.sched_getaffinity(0), original)

    def test_durable_sequence_and_groups(self):
        samples = []
        for i in range(128):
            due = i // 4 * service.PERIOD
            samples.append(dict(key=i+1, sequence=i+1, high=i//4*4+4,
                                due_ns=due, send_ns=due+100, end_ns=due+300))
        metrics = service.row_metrics(samples, 4)
        self.assertEqual(metrics["group_sizes"], [4] * 32)
        self.assertEqual(metrics["latency"]["p50_ns"], 300)
        for name, value in (("sequence", 1), ("high", 3), ("end_ns", 90), ("due_ns", 50), ("send_ns", 301)):
            with self.subTest(name=name), self.assertRaises(ValueError):
                service.row_metrics([samples[0], {**samples[1], name: value}, *samples[2:]], 4)

    def test_worker_placement_and_replay(self):
        for topology, expected in [
            (["0"], (0, 0, 0)),
            (["0", "1"], (0, 1, 1)),
            (["0-1", "0-1", "2"], (0, 2, 1)),
            (["0-1", "0-1", "2-3", "2-3"], (0, 2, 3)),
            (["0-1", "0-1", "2-3", "2-3", "4"], (0, 2, 4)),
        ]:
            cpus = list(range(len(topology)))
            siblings = dict(zip(map(str, cpus), topology))
            self.assertEqual(latency.choose(cpus, siblings), expected)
            server, client, worker = expected
            plan = dict(server=server, client=client, worker=worker, available=cpus, siblings=siblings)
            latency.describe_placement(plan)
            with self.assertRaises(ValueError):
                latency.describe_placement(dict(plan, worker=worker + 1))
