# SPDX-License-Identifier: Apache-2.0
"""Correlate reordered and fragmented Linux responses with actual group syncs."""

from copy import deepcopy
import unittest

import socket_trace as trace


class SocketTrace(unittest.TestCase):
    def setUp(self):
        # The second peer reads half a frame before the first sync. Its
        # first reply fragment overtakes key zero's delayed final fragment.
        self.events = [
            [1, 1, 2, 2, 105, 140, 180, 185, 2, 1],
            [0, 1, 1, 1, 104, 104, 190, 210, 1, 2],
            [1, 2, 3, 4, 220, 220, 270, 280, 1, 1],
            [0, 2, 4, 4, 230, 230, 281, 282, 1, 1],
        ]
        self.syncs = [[110, 125], [150, 170], [240, 260]]
        self.samples = [dict(send_ns=1, end_ns=100, sequence=1, high=1),
                        dict(send_ns=2, end_ns=95, sequence=2, high=2),
                        dict(send_ns=110, end_ns=190, sequence=4, high=4),
                        dict(send_ns=111, end_ns=190, sequence=3, high=4)]

    def check(self, events, syncs):
        raw = trace.encode(events, syncs)
        return trace.validate(trace.parse(raw), self.samples, 2, 100)

    def test_fragmented_io_and_out_of_order_replies(self):
        points = self.check(self.events, self.syncs)
        self.assertEqual([p["fsync_ns"] for p in points], [15, 20, 20, 20])
        self.assertEqual(points[1], dict(read_ns=5, full_read_ns=40, send_ns=80, reply_ns=85,
                                         server_commit_ns=80, fsync_ns=20))
        # The client may finish reading before the server sees send return.
        self.assertEqual(points[0]["reply_ns"], 110)

    def test_frame_identity_and_order(self):
        for field, value in enumerate([0, 2, 1, 3, 101, 151, 164, 191, 1, 17]):
            changed = deepcopy(self.events)
            changed[0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.check(changed, self.syncs)

    def test_sync_must_follow_group_and_precede_reply(self):
        for syncs in (self.syncs[:-1], self.syncs + [[300, 310]],
                      [[110, 125], [115, 170], [240, 260]],
                      [[110, 125], [150, 181], [240, 260]],
                      [[110, 125], [150, 170], [222, 260]]):
            with self.subTest(syncs=syncs), self.assertRaises(ValueError):
                self.check(self.events, syncs)

    def test_exact_framing_and_digest(self):
        raw = trace.encode(self.events, self.syncs)
        for data in (b"", raw[:-1], raw + b"\0", b"XXXX" + raw[4:]):
            with self.assertRaises(ValueError):
                trace.parse(data)
        altered = trace.parse(raw)
        altered["syncs"][0][1] -= 1
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            trace.validate(altered, self.samples, 2, 100)
