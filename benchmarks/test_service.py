# SPDX-License-Identifier: Apache-2.0
"""Check latency accounting, durable group boundaries and release of CPU masks."""

import os
import subprocess
import unittest

import latency
import service
import sustained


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
            (["0,2", "unknown", "0,2"], (0, 1, 2)),
            (["0-1", "0-1", "2"], (2, 0, 1)),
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

    def test_sparse_siblings_and_missing_topology(self):
        cpus = [2, 11, 12, 21]
        topology = {"2": "2,12", "11": "11,21", "12": "2,12", "21": "11,21"}
        self.assertEqual(latency.choose(cpus, topology), (2, 11, 21))
        topology["21"] = "21"
        self.assertEqual(latency.choose(cpus, topology), (2, 11, 21))
        plan = dict(available=cpus, siblings={str(cpu): "unknown" for cpu in cpus},
                    server=2, client=21, worker=11)
        self.assertIn("unverified", latency.describe_placement(plan))

    def test_inherited_linux_thread_masks(self):
        plan = latency.placement()
        with latency.pinned(plan):
            with latency.launching():
                child = subprocess.Popen(["sleep", "10"])
            try:
                masks = latency.writer_masks(child.pid)
                self.assertEqual(masks["server"], [[plan["server"]]])
                self.assertEqual(masks["client"], [[plan["client"]]])
            finally:
                child.terminate()
                child.wait(timeout=5)

    def test_all_write_trials_replay_thread_masks(self):
        plan = dict(server=2, client=11)
        runs = [dict(cpu_masks=dict(server=[[2]], client=[[11], [11]])) for _ in range(4)]
        data = dict(sustained=dict(runs=[runs[0]]), caps=dict(runs=[dict(observation=runs[1])]),
                    timing=dict(trials=[dict(pairs=[dict(control=runs[2], probe=runs[3])])]))
        self.assertIn("All 4", sustained.verify_placements(data, plan))
        for run in runs:
            for role, masks in (("client", [[11], [2]]), ("server", []), ("server", [[2, 3]])):
                original = run["cpu_masks"][role]
                run["cpu_masks"][role] = masks
                with self.assertRaisesRegex(ValueError, role):
                    sustained.verify_placements(data, plan)
                run["cpu_masks"][role] = original
