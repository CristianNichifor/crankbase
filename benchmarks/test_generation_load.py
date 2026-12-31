# SPDX-License-Identifier: Apache-2.0
"""Replay two distinct sealed windows and a durable write in the successor."""

from copy import deepcopy
import struct
import unittest
from unittest.mock import patch

import generation_load as load
import journal_oracle
from stress import digest
from sustained import packet
from test_journal64 import group
from test_row import checksum


def fixture():
    files, sizes, seals, snapshots, runs, captured = {}, [0] * 16, [0] * 16, [], [], []
    for gen in (1, 2):
        high = gen * 64
        entries = [packet(key, gen, high-key) for key in range(64)]
        samples = [dict(due_ns=0, send_ns=1, submitted_ns=2, outq_bytes=0,
                        end_ns=500, sequence=high-key, high=high) for key in range(64)]
        replies = b"".join(struct.pack("<QQ", high-key, high) for key in range(64))
        runs.append(dict(samples=samples, reply_sha256=digest(replies),
                         memory=[dict(peak_kib=4000, rss_kib=3800)] * 2))
        snapshots.append(digest(b"".join(entries)))
        journal = group(high-63, entries[::-1])
        seal = journal[:24] + journal[-20:]
        captured.append(seal.hex())
        sizes[gen-1] = len(journal)
        seals[gen-1] = checksum(seal)
        hashes, state = journal_oracle.pax(samples, base=high-64, generation=gen)
        files.update(hashes)
        body = struct.pack("<7Q", 0x314d4247, 1, 64, gen, len(journal), checksum(seal), state)
        files[f"m{gen:016x}"] = digest(body + struct.pack("<Q", checksum(body)))
    active = struct.pack("<36Q", 0x31474243, 1, 64, 3, *sizes, *seals)
    files["ACTIVE"] = digest(active + struct.pack("<Q", checksum(active)))
    files["j0000000000000003"] = digest(group(129, [packet(0, 3, 129)]))
    retries = b"".join(struct.pack("<QQ", seq, 129) for seq in [129, *range(127, 64, -1)])
    live = digest(packet(0, 3, 129) + b"".join(entries[1:]))
    return dict(live=[live, live], retained=["j0000000000000001", "j0000000000000003"], runs=runs, files=files, seals=captured, snapshots=snapshots, next_ack=[129, 129],
                parent_retained=True, exported=[2, 0], observed=[[1, True], [64, False]],
                retries=retries.hex(), cutovers=[64, 123, 128, 234], worker=[2],
                masks=dict(server=[[1]], client=[[0]]))


class GenerationLoad(unittest.TestCase):
    @patch.object(load, "SPAN", 64)
    def test_receipt_rejects_lost_pins_bad_seals_and_impossible_switches(self):
        plan = dict(server=1, client=0, worker=2)
        original = fixture()
        self.assertEqual(len(load.verify(original, plan)), 2)
        for name, value in (("snapshots", original["snapshots"][::-1]), ("seals", original["seals"][::-1]),
                            ("cutovers", [64, 600, 128, 100]), ("next_ack", [1, 1]), ("retries", ""),
                            ("parent_retained", False), ("live", []), ("retained", []), ("observed", [[1, False], [64, True]]),
                            ("worker", [1]), ("files", {**original["files"], "j0000000000000001": ""})):
            with self.subTest(field=name), self.assertRaises(ValueError):
                load.verify(dict(original, **{name: value}), plan)
        bad = deepcopy(original)
        bad["runs"][1]["samples"][0]["sequence"] = 64
        with self.assertRaises(ValueError):
            load.verify(bad, plan)

    @patch.object(load, "SPAN", 64)
    def test_paired_export_reconstructs_journal_from_reply_order(self):
        import export_load
        parent = fixture()
        initial = load.metadata(parent["seals"][0], [64], 1)
        files = {k: v for k, v in parent["files"].items() if not k.endswith("2")}
        journal = group(65, [packet(key, 2, 128-key) for key in reversed(range(64))])
        files["j0000000000000002"] = digest(journal)
        files["j0000000000000003"] = digest(b"")
        item = dict(run=parent["runs"][1], seals=parent["seals"][1], files=files,
                    reopened=parent["snapshots"][1])
        export_load.verify_store(item, parent, initial)
        for key in files:
            with self.subTest(key=key), self.assertRaises(ValueError):
                export_load.verify_store(dict(item, files={**files, key: ""}), parent, initial)
        with self.assertRaises(ValueError):
            export_load.verify_store(dict(item, reopened=parent["snapshots"][0]), parent, initial)
