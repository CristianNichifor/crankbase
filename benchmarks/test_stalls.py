# SPDX-License-Identifier: Apache-2.0
"""Client backlog accounting and server trace alignment."""

import unittest

import stalls
import stall_trace
from test_stall_trace import encode, events


def sample(due, send, submitted, end):
    return dict(due_ns=due, send_ns=send, submitted_ns=submitted, end_ns=end)


class StallTests(unittest.TestCase):
    def test_strict_gap_and_same_timestamp_wave(self):
        t = stalls.THRESHOLD
        result = stalls.backlog([sample(0, 1, 2, 10), sample(0, 3, 4, t + 10),
                                 sample(5, 6, 7, 2*t + 11), sample(5, 6, 2*t + 11, 2*t + 12),
                                 sample(2*t + 11, 2*t + 12, 2*t + 13, 2*t + 14)])
        self.assertEqual(result["gaps"], [dict(start_ns=t + 10, end_ns=2*t + 11,
                                               gap_ns=t + 1, due_pending=2, submitted_pending=1)])
        self.assertEqual(result["submitted_peak"], 3)
        self.assertEqual(result["pending_at_last_wave"], 3)
        self.assertEqual(result["driver_p50_ns"], 1)
        self.assertEqual(result["drain_ns"], 3)

    def test_unrelated_clock_origin_rejected(self):
        trace = stall_trace.parse(encode(events()))
        run = dict(start_ns=10, metrics=dict(commits=1),
                   samples=[sample(0, 1, 2, 130), sample(0, 1, 2, 131)])
        self.assertEqual(stalls.correlate(run, trace)["counters"]["max_wal_fsync_ns"], 100)
        run["start_ns"] += 200
        with self.assertRaisesRegex(ValueError, "trace does not cover"):
            stalls.correlate(run, trace)
