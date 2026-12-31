# SPDX-License-Identifier: Apache-2.0
"""Check schedule replay, missing samples and queue-inclusive read latency."""

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import read_load as load


def receipt():
    oracle = load.answers("smoke")
    trials = []
    for count in load.CLIENTS:
        streams = []
        for i in range(count):
            stream = []
            for wave in range(load.WAVES["smoke"]):
                col = load.column(wave, i)
                due = wave * load.PERIOD_NS
                stream.append(dict(column=col, due_ns=due, send_ns=due + i,
                                   deadline_ns=due + load.PERIOD_NS, end_ns=due + 1_000_000,
                                   missed=False, reply=oracle[col]))
            streams.append(stream)
        warmup = [s[0]["reply"] for s in streams]
        trials.append(dict(warmup=warmup, streams=streams, **load.evidence(warmup, streams)))
    pair = dict(control=deepcopy(trials[0]), background=deepcopy(trials[0]),
                checkpoint_bytes=88 + load.TAIL * load.COLUMNS * 8, restore_sha256=load.restored_digest(),
                checkpoints=[dict(start_ns=1, end_ns=40_000_000, rows=255),
                             dict(start_ns=41_000_000, end_ns=101_000_000, rows=255)])
    return dict(profile="smoke", period_ns=load.PERIOD_NS, trials=trials, interference=pair)


class ReadLoad(unittest.TestCase):
    def test_driver_lag_and_drain_are_included(self):
        data = receipt()
        last = data["trials"][0]["streams"][0][-1]
        last.update(send_ns=last["due_ns"] + 9_000_000, end_ns=last["due_ns"] + 10_000_000, missed=True)
        first = data["trials"][0]
        first.update(load.evidence(first["warmup"], first["streams"]))
        text = load.render(json.loads(json.dumps(data)), "smoke")
        self.assertIn("| 1 | 20 | 190.5 | 1.000 | 1.000 | 10.000 | 1 | 9.000 |", text)
        self.assertIn("| 4 | 80 | 800.0 |", text)

    def test_control_pair_overlap_and_threshold(self):
        data = receipt()
        bg = data["interference"]["background"]
        for delta, verdict in ((149_999, "within"), (150_000, "at or above")):
            bg["streams"][0][0]["end_ns"] = 1_000_000 + delta
            bg.update(load.evidence(bg["warmup"], bg["streams"]))
            text = load.render(data, "smoke")
            self.assertIn(f"{verdict} the +15% threshold", text)
            self.assertIn("1 finished within it and 2 process intervals overlapped", text)

    def test_reject_incomplete_interference(self):
        for mutate in (lambda p: p.update(restore_sha256="ab"),
                       lambda p: p.update(checkpoint_bytes=88),
                       lambda p: p.update(checkpoints=[]),
                       lambda p: p["checkpoints"][0].update(rows=256),
                       lambda p: p["checkpoints"][1].update(start_ns=2),
                       lambda p: p.update(checkpoints=[dict(start_ns=2_000_000, end_ns=3_000_000, rows=255)]),
                       lambda p: p["background"]["streams"][0].pop(),
                       lambda p: p["background"].update(reply_sha256="ab"),
                       lambda p: p["control"]["latency"].update(p999_ns=0),
                       lambda p: p["control"]["latency"]["buckets"].update(overflow=5)):
            data = receipt()
            mutate(data["interference"])
            with self.assertRaises(ValueError):
                load.render(data, "smoke")

    def test_shape_and_warmup(self):
        for mutate in (lambda d: d["trials"].pop(),
                       lambda d: d["trials"][1]["streams"].pop(),
                       lambda d: d["trials"][0]["streams"][0].pop(),
                       lambda d: d["trials"][1]["warmup"].reverse(),
                       lambda d: d.update(profile="chunk"),
                       lambda d: d.update(period_ns=1)):
            data = receipt()
            mutate(data)
            with self.assertRaises(ValueError):
                load.render(data, "smoke")

    def test_each_reply_and_timestamp(self):
        for key, value in (("column", 0), ("reply", "ab"), ("due_ns", 0), ("missed", True),
                           ("missed", 0), ("deadline_ns", 10), ("send_ns", 0), ("end_ns", 0),
                           ("send_ns", 5_000_000.0), ("end_ns", 10**12)):
            data = receipt()
            data["trials"][1]["streams"][2][1][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                load.render(data, "smoke")

    def test_late_driver_keeps_all_ticks_and_handles_partial_replies(self):
        oracle = load.answers("smoke")

        class Peer:
            pending = b""

            def sendall(self, request):
                self.pending += bytes.fromhex(oracle[int.from_bytes(request, "little")])

            def recv(self, size):
                part = self.pending[:min(size, 24)]
                self.pending = self.pending[len(part):]
                return part

        peer = Peer()
        # The driver wakes after all ticks were due. Every request must still be sent.
        ticks = [0] + list(range(20_000_000, 20_000_100))
        with patch.object(load, "perf_counter_ns", side_effect=ticks), \
                patch.object(load, "select", return_value=([peer], [], [])):
            data = load.trial([peer], 3, oracle)
        self.assertEqual([s["due_ns"] for s in data["streams"][0]], [0, 5_000_000, 10_000_000])
        self.assertTrue(all(s["missed"] for s in data["streams"][0]))
        self.assertFalse(peer.pending)
        load.report(data, 1, 3, oracle)
