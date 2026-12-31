# SPDX-License-Identifier: Apache-2.0
"""Replay scheduled projections during a bounded second-store publication."""

from copy import deepcopy
from hashlib import sha256
import unittest
from unittest.mock import Mock, patch

import chunk_flush as flush
from test_store import checksum, pack


def receipt():
    words = [0x314D4243, 1, 1, 1, 1, 0, 1500, 1, 1, 1, 256, 123]
    manifest = pack(words + [checksum(words)])
    files = {"MANIFEST": 104, flush.SEGMENT: 3_072_080, flush.INDEX: 6_068}
    store = dict(files=files, manifest=manifest.hex(),
                 sha256={"MANIFEST": sha256(manifest).hexdigest(),
                         flush.SEGMENT: "01" * 32, flush.INDEX: "02" * 32})
    oracle = flush.answers(256)
    stream = []
    for wave in range(3):
        col = flush.column(wave, 0)
        due = wave * 5_000_000
        stream.append(dict(column=col, due_ns=due, send_ns=due + 1,
                           deadline_ns=due + 5_000_000, end_ns=due + 1_000_000,
                           missed=False, reply=oracle[col]))
    warmup = [stream[0]["reply"]]
    trial = dict(streams=[stream], warmup=warmup, **flush.evidence(warmup, [stream]))
    return dict(profile="smoke", period_ns=5_000_000, input_bytes=3_072_020,
                flushed=store, pinned=deepcopy(store), readback=flush.expected(256).decode(),
                control=deepcopy(trial), background=dict(trial, ack="1\n", elapsed_ns=10_500_000))


class ChunkFlush(unittest.TestCase):
    def test_schedule_ends_at_observed_exit_and_preserves_drain(self):
        data = receipt()
        bg = data["background"]
        bg["streams"][0][-1]["send_ns"] = 10_600_000
        for extra, verdict in ((149_999, "within"), (150_000, "at or above")):
            bg["streams"][0][0]["end_ns"] = 1_000_000 + extra
            bg.update(flush.evidence(bg["warmup"], bg["streams"]))
            text = flush.render(data, "smoke")
            self.assertIn("2 of 3 requests", text)
            self.assertIn("0.500 ms beyond exit", text)
            self.assertIn(f"{verdict} the +15% target", text)

    def test_incomplete_or_altered_trials(self):
        for mutate in (lambda d: d["background"].update(elapsed_ns=10_000_000),
                       lambda d: d["background"].update(ack="2\n"),
                       lambda d: d["control"]["streams"][0].pop(),
                       lambda d: d["background"]["streams"][0][0].update(reply="00"),
                       lambda d: d["control"].update(reply_sha256=""),
                       lambda d: d["control"]["latency"].update(p99_ns=4),
                       lambda d: d.update(readback=""),
                       lambda d: d["flushed"]["files"].update(MANIFEST=1),
                       lambda d: d["flushed"]["sha256"].update(MANIFEST="00" * 32)):
            data = receipt()
            mutate(data)
            with self.assertRaises(ValueError):
                flush.render(data, "smoke")

    def test_identical_but_invalid_manifest(self):
        data = receipt()
        for store in (data["flushed"], data["pinned"]):
            store["manifest"] = "00" * 104
            store["sha256"]["MANIFEST"] = sha256(bytes(104)).hexdigest()
        with self.assertRaisesRegex(ValueError, "manifest"):
            flush.render(data, "smoke")

    def test_late_schedule_catches_up_after_exit(self):
        oracle = flush.answers(256)
        process = Mock()

        class Peer:
            pending = b""

            def sendall(self, request):
                self.pending += bytes.fromhex(oracle[int.from_bytes(request, "little")])

            def recv(self, size):
                part = self.pending[:min(size, 24)]
                self.pending = self.pending[len(part):]
                return part

        peer = Peer()

        def ready(readers, *_):
            return readers, [], []

        with patch.object(flush, "perf_counter_ns", side_effect=range(11_000_000, 11_000_100)), \
                patch.object(flush, "select", side_effect=ready):
            elapsed, stream = flush.schedule(peer, oracle, 0, process)
        self.assertEqual([s["due_ns"] for s in stream], [0, 5_000_000, 10_000_000])
        self.assertLess(stream[0]["send_ns"], elapsed)
        self.assertGreater(stream[1]["send_ns"], elapsed)
        self.assertFalse(peer.pending)
        process.wait.assert_called_once()
