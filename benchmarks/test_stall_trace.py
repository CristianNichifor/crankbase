# SPDX-License-Identifier: Apache-2.0
"""Replay syscall trace boundaries against synthetic ACK intervals."""

from errno import EINTR
import struct
import unittest

import stall_trace as trace


def events():
    startup = [[2*i+1, 2*i+2, 0, 0, 0, 0, kind, 0] for i, kind in enumerate((3, 1, 3, 2, 3, 3))]
    return startup + [
        [20, 30, 0, 0, 1, 0, 0, 1],
        [32, 132, 1, 0, 2, 1, 1, 0],
        [133, 135, 2, 1, 3, 1, 2, 0],
        [136, 137, 3, 1, 3, 1, 3, 0],
        [138, 139, 3, 1, 3, 1, 3, 0],
        [141, 146, 3, 1, 4, 1, 0, -EINTR],
        [148, 150, 4, 1, 4, 2, 0, 2],
    ]


def encode(rows):
    return struct.pack("<4sI", b"CST1", len(rows)) + b"".join(struct.pack("<QQIIIIIi", *row) for row in rows)


class StallTraceTests(unittest.TestCase):
    def setUp(self):
        self.raw = encode(events())
        self.trace = trace.parse(self.raw)
        trace.validate(self.trace, commits=1)

    def test_wait_duration_and_inter_return_gap(self):
        result = trace.summary(self.trace, 20, 150)
        self.assertEqual(result["epoll_wait_gap_ns"], 120)
        self.assertEqual(result["max_epoll_wait_ns"], 10)
        self.assertEqual(result["epoll_overlap_ns"], 17)
        self.assertEqual(result["epoll_calls"], 3)
        self.assertEqual(result["max_wal_fsync_ns"], 100)
        self.assertEqual(result["max_manifest_fsync_ns"], 2)
        self.assertEqual(result["max_directory_fsync_ns"], 1)
        self.assertEqual(result["fsync_overlap_ns"], 104)
        self.assertEqual(result["fsync_calls"], 4)
        self.assertEqual(result["switch_span_ns"], 130)
        self.assertEqual((result["ru_nvcsw"], result["ru_nivcsw"]), (4, 2))

    def test_straddling_call_keeps_maximum_and_clips_overlap(self):
        result = trace.summary(self.trace, 40, 100)
        self.assertEqual(result["max_fsync_ns"], 100)
        self.assertEqual(result["fsync_overlap_ns"], 60)
        self.assertEqual(result["switch_span_ns"], 0)
        self.assertIsNone(result["ru_nvcsw"])
        self.assertIsNone(result["ru_nivcsw"])

    def test_touching_call_does_not_count_as_overlap(self):
        result = trace.summary(self.trace, 30, 32)
        self.assertEqual(result["epoll_calls"] + result["fsync_calls"], 0)
        self.assertEqual(result["switch_span_ns"], 2)
        self.assertEqual(result["ru_nvcsw"], 0)

    def test_framing(self):
        for raw in (b"", encode([]), b"x"+self.raw[1:], self.raw[:-1], self.raw+b"x"):
            with self.assertRaises(ValueError):
                trace.parse(raw)

    def test_reject_inconsistent_trace_even_with_matching_digest(self):
        for index, field, value in ((7, 0, 29), (7, 2, 0), (7, 6, 2), (7, 7, -5), (12, 7, 65)):
            rows = events()
            rows[index][field] = value
            with self.subTest(index=index, field=field), self.assertRaises(ValueError):
                trace.validate(trace.parse(encode(rows)), commits=1)

    def test_commit_count_and_digest(self):
        with self.assertRaises(ValueError):
            trace.validate(self.trace, commits=2)
        self.trace["events"][7][0] += 1
        with self.assertRaisesRegex(ValueError, "digest"):
            trace.validate(self.trace, commits=1)
