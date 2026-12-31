# SPDX-License-Identifier: Apache-2.0
"""Check tenant routing, occupancy and Linux process observations during replay."""

from copy import deepcopy
from hashlib import sha256
import struct
import unittest

import tenant_load as load


def sample(count, numbers, column):
    replies = bytearray()
    for number in numbers:
        visited = count if column else number
        replies.extend(struct.pack("<5Q", number, column, number * 2**32 + column, visited, 64 * visited))
    return dict(visited=count, replies=replies.hex(), reply_sha256=sha256(replies).hexdigest(),
                descriptors=8, sockets=2, rss_kib=2400, peak_kib=2500,
                rollup=dict(Rss=2412, Private_Clean=120, Private_Dirty=512))


class TenantLoad(unittest.TestCase):
    def setUp(self):
        self.data = dict(profile="smoke", connections=1, samples=[
            sample(0, [], 0), sample(1, [1], 0), sample(2, [2], 0), sample(4, [3, 4], 0),
            sample(4, [4, 3, 2, 1], 1499)])

    def test_idle_sizes_and_optional_rollup(self):
        self.assertIn("| Baseline | 0 | 0 |", load.render(self.data, "smoke"))
        self.assertIn("| Revisit | 4 | 256 | 2,400 | 2,500 | 2412 | 632 | 8 |", load.render(self.data, "smoke"))
        self.data["samples"][0]["rollup"] = None
        self.assertIn("| — | — | 8 |", load.render(self.data, "smoke"))
        self.assertEqual(load.COUNTS["chunk"], (1, 256, 512, 1024))

    def test_wrong_identity_or_occupancy_with_matching_digest(self):
        for offset in range(0, 40, 8):
            row = self.data["samples"][-1]
            raw = bytearray.fromhex(row["replies"])
            raw[offset] ^= 1
            invalid = deepcopy(self.data)
            invalid["samples"][-1].update(replies=raw.hex(), reply_sha256=sha256(raw).hexdigest())
            with self.assertRaisesRegex(ValueError, "wrong tenant"):
                load.render(invalid, "smoke")

    def test_invalid_sample_or_descriptor_growth(self):
        for mutate in (lambda d: d["samples"].pop(), lambda d: d.update(connections=True),
                       lambda d: d["samples"][2].update(reply_sha256=""),
                       lambda d: d["samples"][-1].update(descriptors=9),
                       lambda d: d["samples"][0].update(sockets=1),
                       lambda d: d["samples"][0].update(visited=True),
                       lambda d: d["samples"][1].update(peak_kib=1),
                       lambda d: d["samples"][2]["rollup"].update(Private_Dirty=-1),
                       lambda d: d["samples"][2]["rollup"].update(Rss=100)):
            changed = deepcopy(self.data)
            mutate(changed)
            with self.assertRaises(ValueError):
                load.render(changed, "smoke")
