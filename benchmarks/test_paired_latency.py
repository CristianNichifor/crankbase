# SPDX-License-Identifier: Apache-2.0
"""Check timing pair attribution against an independent two-wave TCP fixture."""

from copy import deepcopy
from hashlib import sha256
import struct
import unittest
from unittest.mock import patch

import paired_latency as paired
import socket_trace
import sustained
from test_journal64 import group
from test_sustained import fixture


PLAN = dict(available=[0, 1], siblings={"0": "0", "1": "1"}, server=0, client=1, worker=1)


def receipt():
    raw = fixture()
    start = 1_000_000_000
    events, syncs, journal = [], [], bytearray()
    for wave, keys in enumerate(((1, 0), (0, 1))):
        due = start + wave * 10_000_000
        records = []
        for i, key in enumerate(keys):
            sequence = 2 * wave + i + 1
            read, send = due + 200 + i * 10, due + 400 + i * 10
            events.append([key, wave + 1, sequence, 2 * wave + 2, read, read, send, send + 1, 1, 1])
            records.append(struct.pack("<4sHHIQ1500Q", b"CBU1", 1500, 0, 1, sequence, key, wave + 1, *range(2, 1500)))
        syncs.append([due + 250, due + 350])
        journal.extend(group(wave * 2 + 1, records))
    masks = dict(server=[[0]], client=[[1]])
    raw.update(start_ns=start, masks_before=masks, masks_after=masks,
               files={"JOURNAL": sha256(journal).hexdigest()})
    runs = []
    for build in ("release", "probe"):
        trace = None if build == "release" else socket_trace.parse(socket_trace.encode(events, syncs))
        run = dict(deepcopy(raw), build=build, trace=trace)
        run["metrics"] = paired.metrics(run, 2, 2, build)
        runs.append(run)
    return dict(profile="smoke", waves=2, period_ns=10_000_000, runs=runs)


@patch.object(sustained, "CLIENTS", (2,))
@patch.dict(paired.WAVES, smoke=2)
class PairedLatency(unittest.TestCase):
    def test_server_and_client_intervals_are_separate(self):
        data = receipt()
        self.assertIn("distinct reported cores", paired.render(data, "smoke", PLAN))
        release, probe = data["runs"]
        self.assertNotIn("server_commit", release["metrics"])
        times = probe["metrics"]
        self.assertEqual(times["client_e2e"]["p50_ns"], 500)
        self.assertEqual(times["driver"]["p99_ns"], 100)
        self.assertEqual(times["send_to_read"]["p99_ns"], 110)
        self.assertEqual(times["server_commit"]["p99_ns"], 201)
        self.assertEqual(times["ack"]["p50_ns"], 90)
        self.assertEqual(sum(times["fsync"]["buckets"].values()), 2)
        self.assertEqual(times["fsync"]["p50_ns"], 100)

    def test_rejects_mismatched_results_and_evidence(self):
        data = receipt()
        for path, replacement in ((("metrics", "server_commit", "p50_ns"), 1),
                                  (("metrics", "client_e2e", "p99_ns"), 1),
                                  (("masks_after", "client"), [[0]]),
                                  (("client_nodelay", 1), 0),
                                  (("samples", 0, "sequence"), 3),
                                  (("start_ns",), 1),
                                  (("files", "JOURNAL"), "0" * 64)):
            altered = deepcopy(data)
            target = altered["runs"][1]
            for part in path[:-1]:
                target = target[part]
            target[path[-1]] = replacement
            with self.subTest(path=path), self.assertRaises(ValueError):
                paired.render(altered, "smoke", PLAN)
        data["runs"].reverse()
        with self.assertRaises(ValueError):
            paired.render(data, "smoke", PLAN)

    def test_affinity_limitations_are_visible(self):
        self.assertIn("shared reported core", paired.placement(dict(PLAN, siblings={"0": "0-1", "1": "0-1"})))
        self.assertIn("physical separation unknown", paired.placement(dict(PLAN, siblings={"0": "unknown", "1": "unknown"})))
        self.assertIn("shared logical CPU", paired.placement(dict(available=[0], siblings={"0": "0"},
                                                                  client=0, server=0, worker=0)))
