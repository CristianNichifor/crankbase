# SPDX-License-Identifier: Apache-2.0
"""Match a no-export writer with six rotated export policies."""

from copy import deepcopy
import struct
import unittest
from unittest.mock import patch

import export_load as load
import generation_io as io
import generation_load as g
from stress import digest
from sustained import packet
from test_generation_io import encode, event
from test_generation_load import fixture
from test_journal64 import group


def trace(rows, offset):
    for row in rows:
        row[0] += offset
        row[1] += offset
    return io.parse(encode(rows, offset, offset + 40_000_000))


def second_window(clients, start):
    # Reverse commit order within every wave while preserving peer order.
    # This fixture has 64 scheduled updates regardless of peer count.
    samples, writer = [], [event(2, 4, io.APPEND), event(4, 6, io.DIRECTORY)]
    replies, retries, frames, seals, journal = (bytearray() for _ in range(5))
    for wave in range(64 // clients):
        due = wave * 10_000_000
        high = 64 + (wave+1) * clients
        entries = []
        for peer in range(clients):
            seq = high - peer
            key = wave * clients + peer
            entry = packet(key, 2, seq)
            samples.append(dict(due_ns=due, send_ns=due+1, submitted_ns=due+2, outq_bytes=0,
                                end_ns=due+500+clients, sequence=seq, high=high))
            replies.extend(struct.pack("<QQ", seq, high))
            retries.extend(struct.pack("<QQ", seq, 128))
            frames.extend(entry)
            entries.append(entry)
        block = group(high-clients+1, entries[::-1])
        seals.extend(block[:24] + block[-20:])
        journal.extend(block)
        writer.extend([event(due+110, due+150, io.WRITE, len(block)),
                       event(due+150, due+200, io.APPEND)])
    writer.extend([event(due+210, due+230, io.APPEND), event(due+230, due+240, io.DIRECTORY),
                   event(due+240, due+260, io.WRITE, 296), event(due+270, due+300, io.FILE),
                   event(due+301, due+310, io.DIRECTORY), event(due+310, due+315, io.DIRECTORY)])
    run = dict(samples=samples, start_ns=start+100, reply_sha256=digest(replies),
               memory=[dict(peak_kib=4000, rss_kib=3800)]*2)
    return run, writer, journal, seals, retries, frames


def sample(parent):
    first = group(1, [packet(k, 1, 64-k) for k in reversed(range(64))])
    size, seal = g.metadata(parent["seals"][0], [64], 1)
    seed = g.fingerprint([0x31474243, 1, 64, 2, size, *([0]*15), seal, *([0]*15)])
    trials = []
    for position, (clients, mode) in enumerate(load.windows(3)):
        start = (position + 1) * 100_000_000
        run, writer, second, seals, retries, frames = second_window(clients, start)
        traces = [trace(writer, start)]
        size2, seal2 = g.metadata(seals.hex(), [clients]*(64 // clients), 2)
        active = g.fingerprint([0x31474243, 1, 64, 3, size, size2, *([0]*14), seal, seal2, *([0]*14)])
        files = {"ACTIVE": active, "j0000000000000002": digest(second),
                 "j0000000000000003": digest(b"")}
        worker = []
        if mode == load.CONTROL:
            files["j0000000000000001"] = digest(first)
        else:
            worker = [2]
            files.update({k: v for k, v in parent["files"].items() if k.endswith("1")})
            # Even one padded page crosses the new 1 and 2 MiB intervals.
            lengths = {
                "sync1_generation": [1048656, 1048576, 974848],
                "sync2_generation": [2097232, 974848],
            }.get(mode, [3072080])
            segment = []
            for length in lengths:
                segment.extend([event(22, 22, io.WRITE, length), event(22, 22, io.FILE)])
            traces.append(trace([event(20, 21, io.DIRECTORY), *segment,
                                 event(26, 27, io.WRITE, 6068), event(27, 30, io.FILE),
                                 event(31, 32, io.DIRECTORY), event(32, 33, io.DIRECTORY),
                                 event(33, 35, io.WRITE, 64), event(35, 40, io.FILE),
                                 *[event(i, i+1, io.DIRECTORY) for i in range(41, 45)]], start))
        trials.append(dict(run=run, mode=mode, clients=clients, masks=parent["masks"], worker=worker,
                           warm=[64, 64], traces=traces, files=files, reopened=digest(frames),
                           retries=retries.hex(), seals=seals.hex()))
    return dict(trials=trials, workflow_number=3, seed=seed, parent_sha256=digest(first))


class MatchedExports(unittest.TestCase):
    def test_strict_targets(self):
        self.assertEqual(load.targets(15_000_000, None), "— | Missed | —")
        self.assertEqual(load.targets(11_500_000, 10_000_000), "+15.00% | Met | Missed")
        self.assertEqual(load.targets(11_499_999, 10_000_000), "+15.00% | Met | Met")
        self.assertEqual(load.targets(16_000_000, 20_000_000), "-20.00% | Missed | Met")

    def test_rotation(self):
        orders = [load.trial_order(i) for i in range(1, 7)]
        for position in range(1, 7):
            self.assertEqual({row[position] for row in orders}, set(load.MODES))
        self.assertEqual(orders[0], load.trial_order(7))
        for bad in (False, 0, -1, 0.5):
            with self.assertRaises(ValueError):
                load.trial_order(bad)

    @patch.object(g, "SPAN", 64)
    def test_replay_binds_input_store_and_control(self):
        parent = fixture()
        data = sample(parent)
        plan = dict(server=1, client=0, worker=2)
        text = load.render(data, parent, plan)
        self.assertIn("Writer only recorded 1 journal syncs", text)
        for clients in (16, 32, 64):
            self.assertIn(f"| {clients} | Writer only |", text)
            self.assertIn(f"| {clients} | 96 MiB/s + 1 MiB sync | 0.001 | 0.001 | +0.00%", text)
        for interval in (1, 2, 4, 8):
            self.assertIn(f"96 MiB/s + {interval} MiB sync", text)
        self.assertIn("longest of 2 periodic", text)
        self.assertIn("longest of 1 periodic", text)
        for key in ("seed", "parent_sha256", "workflow_number"):
            with self.subTest(field=key), self.assertRaises(ValueError):
                load.render(dict(data, **{key: 1}), parent, plan)
        for key in ("worker", "reopened", "files", "traces"):
            bad = deepcopy(data)
            bad["trials"][0][key] = bad["trials"][1][key] if key != "reopened" else ""
            with self.subTest(field=key), self.assertRaises(ValueError):
                load.render(bad, parent, plan)
        data["trials"][0]["files"]["j0000000000000001"] = ""
        with self.assertRaises(ValueError):
            load.render(data, parent, plan)

    @patch.object(g, "SPAN", 64)
    def test_replay_rejects_reordered_writers_even_with_rotated_labels(self):
        data = sample(fixture())
        data["trials"].insert(6, data["trials"].pop(1))
        data["workflow_number"] += 1
        with self.assertRaisesRegex(ValueError, "lifetime"):
            load.check_order(data)


    @patch.object(g, "SPAN", 64)
    def test_clients_own_distinct_schedules_and_all_retry_keys(self):
        parent = fixture()
        data = sample(parent)
        plan = dict(server=1, client=0, worker=2)
        self.assertEqual([(t["clients"], t["mode"]) for t in data["trials"][-4:]],
                         [(16, load.CONTROL), (16, "sync1_generation"),
                          (32, load.CONTROL), (32, "sync1_generation")])
        bad = deepcopy(data)
        bad["trials"][-1]["clients"] = 16
        with self.assertRaisesRegex(ValueError, "different clients"):
            load.render(bad, parent, plan)
        bad = deepcopy(data)
        bad["trials"][-3]["retries"] = bad["trials"][-1]["retries"]
        with self.assertRaisesRegex(ValueError, "latest retry"):
            load.render(bad, parent, plan)
        data["trials"][-2]["run"]["samples"][32]["due_ns"] = 0
        with self.assertRaisesRegex(ValueError, "scheduled timestamps"):
            load.render(data, parent, plan)
