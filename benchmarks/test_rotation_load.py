# SPDX-License-Identifier: Apache-2.0
"""Check checkpoint evidence against a one-wave history with reversed delivery."""

from copy import deepcopy
from hashlib import sha256
import struct
import unittest

from journal_oracle import pax
from rotation_load import render
from sustained import packet
from test_journal64 import group
from test_row import checksum


def digest(data):
    return sha256(data).hexdigest()


class RotationReceipt(unittest.TestCase):
    def setUp(self):
        sequences = list(range(64, 0, -1))
        samples = [dict(sequence=i) for i in sequences]
        records = [packet(key, 1, seq) for key, seq in enumerate(sequences)]
        original = group(1, records[::-1])
        seals = checksum(original[:24] + original[-20:])
        self.run = dict(ancestry_digest=seals, observation=dict(waves=1, samples=samples,
                        journal_bytes=len(original), metrics=dict(commits=1)))
        hashes, state = pax(samples)
        body = struct.pack("<7Q", 0x31524243, 1, 64, state, len(original), seals, 1)
        head = body + struct.pack("<Q", checksum(body))
        hashes.update({"CBJ2.MANIFEST": digest(head), "JOURNAL.NEXT": digest(head)})
        appended = packet(0, 2, 65)
        next_hash = digest(head + group(65, [appended]))
        retries = [(seq, 64) for seq in sequences] + [(65, 65), (65, 65)]
        retries += [(seq, 65) for seq in sequences[1:]]
        current = digest(b"".join(records))
        batch1 = struct.pack("<4sHHIQ", b"CBI1", 1500, 0, 64, 1) + b"".join(row[20:] for row in records[::-1])
        batch2 = struct.pack("<4sHHIQ", b"CBI1", 1500, 0, 1, 2) + appended[20:]
        self.data = dict(export_sha256=[digest(batch1), digest(batch2)], manifest=head.hex(), sealed_up_to_lsn=64, sealed=hashes,
                         resumed={**hashes, "JOURNAL.NEXT": next_hash},
                         current_sha256=[current, current, digest(appended + b"".join(records[1:]))],
                         replies=b"".join(struct.pack("<QQ", *pair) for pair in retries).hex(),
                         elapsed_ns=12345, peak_rss_kib=2048)

    def test_replay_rejects_changed_ancestry_and_retries(self):
        self.assertIn("| 64 | 65 |", render(self.data, self.run))
        for field in self.data:
            bad = deepcopy(self.data)
            bad[field] = 0
            with self.subTest(field=field), self.assertRaises(ValueError):
                render(bad, self.run)
        self.run["ancestry_digest"] ^= 1
        with self.assertRaises(ValueError):
            render(self.data, self.run)
