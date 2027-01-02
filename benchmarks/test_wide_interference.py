# SPDX-License-Identifier: Apache-2.0
"""Replay synthetic schedules without running a performance trial."""

from copy import deepcopy
import json
import unittest

from test_generation_io import encode, event
import wide_interference as wide


def sample(due, result):
    return dict(due_ns=due, start_ns=due, end_ns=due + 100, result=result)


def publication(gen, due, first):
    # A short trace with a real interval covering the next scheduled write.
    events = [event(due + 10, due + 11, 3), event(first, first + 10, 0, 3072080),
              event(first + 10, first + 11, 2), event(first + 11, first + 12, 0, 6068),
              event(first + 12, first + 13, 2), event(first + 13, first + 14, 3),
              event(first + 14, first + 15, 3), event(first + 15, first + 16, 0, 64),
              event(first + 16, first + 17, 2),
              *[event(first + i, first + i + 1, 3) for i in range(17, 21)]]
    end = first + 30
    return dict(due_ns=due, start_ns=due, end_ns=end, generation=gen,
                result=wide.io.parse(encode(events, due + 5, end - 1)))


def trial(mode):
    count = 0 if mode == "reader" else wide.WRITES
    writes, checks, reads, exports = [], [], [], []
    for i in range(count):
        due = 1 + 2 * wide.STEP * i
        writes.append(dict(sample(due, []), sql=wide.change(i + 1)))
        checks.append(sample(due + 100, wide.expected(i + 1)))
        if mode == "mixed_export" and (i + 5) % 8 == 0:
            exports.append(publication((i + 5) // 8, due + 100, due + 2 * wide.STEP))
    if mode != "writer":
        for i in range(wide.READS):
            prefix = (i + 1) // 2 if count else 0
            reads.append(sample(1 + wide.STEP * i, wide.groups(prefix)))
    samples = dict(write=writes, verify=checks, analytical=reads, export=exports)
    return dict(epoch_ns=1, samples=samples, lsn=4 + count, final=wide.expected(count))


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runs = {mode: trial(mode) for mode in wide.MODES}
        cls.receipt = dict(plan=wide.PLAN, revision="a" * 40, compiler_sha="b" * 40,
                           run_id="2", run_attempt="1", runs=runs,
                           summary={mode: wide.summarize(mode, run) for mode, run in runs.items()})

    def test_roundtrip(self):
        data = json.loads(json.dumps(self.receipt))
        self.assertEqual(wide.report(data), wide.report(self.receipt))
        result = wide.replay(data)["mixed_export"]
        self.assertEqual(result["overlapping_exports"], 12)
        self.assertEqual(result["overlapping_reads"], 96)
        self.assertEqual(result["verify"]["count"], 96)

    def test_tampering(self):
        for path in (("plan", "keys"), ("runs", "writer", "lsn"),
                     ("runs", "mixed_export", "final", "groups", 1, 1),
                     ("summary", "reader", "analytical", "scheduled", "p99_ns"),
                     ("runs", "mixed", "samples", "verify", 1, "result", "values", 0),
                     ("runs", "mixed", "samples", "verify", 1, "due_ns"),
                     ("runs", "reader", "samples", "analytical", 2, "result", 0, 1),
                     ("runs", "mixed_export", "samples", "export", 3, "generation"),
                     ("runs", "mixed_export", "samples", "export", 0, "result", "events", 1, 4)):
            with self.subTest(path=path):
                data = deepcopy(self.receipt)
                value = data
                for field in path[:-1]:
                    value = value[field]
                value[path[-1]] += 1
                with self.assertRaises(ValueError):
                    wide.replay(data)

    def test_prefix_bounds(self):
        for index, prefix in ((1, 0), (0, 2)):
            run = trial("mixed")
            run["samples"]["analytical"][index]["result"] = wide.groups(prefix)
            with self.assertRaisesRegex(ValueError, "impossible grouped prefix"):
                wide.summarize("mixed", run)

    def test_idle_launcher_is_not_export_overlap(self):
        run = trial("mixed_export")
        exports = run["samples"]["export"]
        for i, original in enumerate(exports):
            due = original["due_ns"]
            exports[i] = publication(i + 1, due, due + 2 * wide.STEP + 500)
        with self.assertRaisesRegex(ValueError, "no repeated concurrent publication"):
            wide.summarize("mixed_export", run)

    def test_no_concurrent_sql(self):
        run = trial("mixed")
        for i, item in enumerate(run["samples"]["analytical"]):
            item["start_ns"] += 500
            item["end_ns"] += 500
            item["result"] = wide.groups(i // 2 + 1)
        with self.assertRaisesRegex(ValueError, "no concurrent SQL"):
            wide.summarize("mixed", run)


if __name__ == "__main__":
    unittest.main()
