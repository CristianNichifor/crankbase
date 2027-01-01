# SPDX-License-Identifier: Apache-2.0
"""Replay deterministic interleavings without starting a service."""

from collections import Counter
import json
import unittest

import htap_scale as scale


AFFINITY = dict(client=1, server=0, worker=1, available=[0, 1], siblings={"0": "0", "1": "1"})


def trial(mixed):
    plan = scale.workload("smoke", 8, mixed)
    rows = {k: (1, 2 * (k % 4) + (k // 4) % 2) for k in range(256)}
    writes = [[] for _ in range(4)]
    readers = [[] for _ in range(plan["analytical_sessions"])]
    checks = []

    for i in range(16):
        due = scale.PERIOD_NS * i
        for lane in range(4):
            key = i * 4 + lane
            group = 2 * lane + (1 - i % 2)
            rows[key] = (2, group)
            writes[lane].append(dict(scheduled_ns=due, send_ns=due, reply_ns=due + 10, change=[key, 1, group]))
        totals = Counter()
        for version, group in rows.values():
            totals[group] += version
        groups = sorted(totals.items())
        if mixed:
            if i % 2 == 0:
                for reader in readers:
                    reader.append(dict(scheduled_ns=due, send_ns=due + 1, reply_ns=due + 11, groups=groups))
            point = dict(scheduled_ns=due + 13, send_ns=due + 14, reply_ns=due + 16, observed=rows[i * 4])
            checks.append(dict(scheduled_ns=due + 10, send_ns=due + 11, reply_ns=due + 13,
                               groups=groups, point=point))
    return dict(workload=plan, masks=dict(server=[[0]], client=[[1]] * plan["open_sessions"]),
                samples=dict(write=writes, analytical=readers, verify=checks), final_groups=groups)


class Scale(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pair = dict(baseline=trial(False), mixed=trial(True))
        summary = {k: scale.summarize(run, run["workload"], AFFINITY) for k, run in pair.items()}
        cls.raw = json.dumps(dict(metadata=scale.htap.CB_METADATA, revision="a" * 40, compiler_sha="b" * 40,
                                  run_id="1", run_attempt="2", affinity=AFFINITY, profile="smoke", clients=[8],
                                  runs={"8": pair}, summary={"8": summary}))

    def test_roundtrip(self):
        pair = scale.replay(json.loads(self.raw))["8"]
        self.assertEqual(pair["baseline"]["write"]["count"], 64)
        self.assertNotIn("analytical", pair["baseline"])
        mixed = pair["mixed"]
        self.assertEqual(mixed["write"]["queue"]["p999_ns"], 0)
        self.assertEqual(mixed["peak_writers"], 4)
        self.assertEqual(mixed["analytical_write_overlap_ns"], 8 * 9)
        self.assertEqual(mixed["analytical"]["count"], 24)
        self.assertEqual(mixed["verify_group"]["count"], 16)
        self.assertEqual(mixed["ack_to_verified"]["p99_ns"], 6)
        self.assertEqual(scale.distribution(range(1, 1001)),
                         dict(p50_ns=500, p95_ns=950, p99_ns=990, p999_ns=999, max_ns=1000))

    def test_corruption(self):
        for mutate in (
            lambda r: r["samples"]["write"][0].pop(),
            lambda r: r["samples"]["write"][1][0].update(change=[0, 1, 1]),
            lambda r: r["samples"]["analytical"][0][1].update(scheduled_ns=0),
            lambda r: r["samples"]["analytical"][0][1].update(groups=r["final_groups"]),
            lambda r: r["samples"]["verify"][0].update(scheduled_ns=0),
            lambda r: r["samples"]["verify"][0]["point"].update(observed=[1, 0]),
            lambda r: r["samples"]["verify"][0]["groups"][1].__setitem__(1, 32),
            lambda r: r["final_groups"].pop(),
            lambda r: r["masks"].update(server=[[1]]),
            lambda r: r["workload"].update(open_sessions=9),
        ):
            receipt = json.loads(self.raw)
            mutate(receipt["runs"]["8"]["mixed"])
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                scale.replay(receipt)
        for key in ("runs", "summary"):
            receipt = json.loads(self.raw)
            receipt[key]["8"].pop("baseline")
            with self.assertRaises(ValueError):
                scale.replay(receipt)

    def test_incomparable_prefixes(self):
        # Both views individually fit the same time interval. No serial
        # service could expose one writer alone to each of two clients.
        receipt = json.loads(self.raw)
        run = receipt["runs"]["8"]["mixed"]
        readers = run["samples"]["analytical"]
        for lane in (0, 1):
            values = [32] * 8
            values[2 * lane:2 * lane + 2] = [31, 34]
            readers[lane][0]["groups"] = list(enumerate(values))
        with self.assertRaisesRegex(ValueError, "snapshot order"):
            scale.audit(run["workload"], run["samples"], run["final_groups"])

    def test_no_idle_overlap(self):
        receipt = json.loads(self.raw)
        for stream in receipt["runs"]["8"]["mixed"]["samples"]["analytical"]:
            for read in stream:
                read.update(send_ns=read["scheduled_ns"] + 10)
        with self.assertRaisesRegex(ValueError, "no analytical overlap"):
            scale.replay(receipt)

    def test_bounds_and_disjoint_ownership(self):
        for clients in scale.CLIENTS:
            plan = scale.workload("hosted", clients, True)
            self.assertEqual(plan["open_sessions"], clients)
            self.assertEqual(plan["writers"], clients // 2)
            keys = set()
            count = plan["keys"]
            for lane in range(plan["writers"]):
                lane_keys = set()
                for key, _, group in scale.changes(plan, lane):
                    self.assertLess(key, 4096)
                    self.assertEqual(group // 2, lane)
                    self.assertNotIn(key, keys)
                    lane_keys.add(key)
                    count += 1
                keys.update(lane_keys)
            self.assertLessEqual(count, 65536)


if __name__ == "__main__":
    unittest.main()
