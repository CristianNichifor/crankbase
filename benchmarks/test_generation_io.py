# SPDX-License-Identifier: Apache-2.0
"""Independent generation I/O replay against synthetic client observations."""

import json
import struct
import unittest

import generation_io as io


def event(a, b, kind, size=0):
    return [a, b, b-a, b-a, size, 1, kind]


def encode(rows, begin=1, end=200_000_000):
    return struct.pack("<4sIQQ", b"CGI1", len(rows), begin, end) + b"".join(
        struct.pack("<QQQQIHH", *r) for r in rows)


class GenerationIOTests(unittest.TestCase):
    def setUp(self):
        self.writer = [
            event(2, 4, 1), event(4, 6, 3),
            event(21, 22, 0, 12064), event(22, 30, 1),
            event(42, 44, 0, 12064), event(45, 110_000_045, 1),
            event(110_000_046, 110_000_048, 1), event(110_000_048, 110_000_049, 3),
            event(110_000_049, 110_000_050, 0, 296), event(110_000_050, 110_000_055, 2),
            event(110_000_056, 110_000_060, 3), event(110_000_060, 110_000_061, 3)]
        self.export = [
            event(15, 17, 3), [20, 50, 20, 15, 3072080, 2, 0],
            event(51, 55, 2), event(56, 57, 0, 6068), event(57, 59, 2),
            event(60, 61, 3), event(61, 62, 3), event(63, 64, 0, 64), event(65, 66, 2),
            *[event(i, i+1, 3) for i in range(66, 70)]]
        self.run = dict(start_ns=10, samples=[
            dict(due_ns=0, submitted_ns=11, send_ns=10, end_ns=30, sequence=3, high=3),
            dict(due_ns=20, submitted_ns=32, send_ns=31, end_ns=111_000_000, sequence=4, high=4)])

    def replay(self):
        writer = json.loads(json.dumps(io.parse(encode(self.writer))))
        export = io.parse(encode(self.export, 14, 72))
        return io.analyze(writer, export, self.run)

    def test_cutover_and_journal_are_distinct(self):
        result = self.replay()
        self.assertEqual(result["replies_during_export"], 1)
        self.assertEqual(result["gaps_over_100ms"], 1)
        self.assertEqual(result["calls"]["journal_fsync"]["calls"], 2)
        self.assertEqual(result["calls"]["switch_fsync"]["calls"], 5)
        self.assertEqual(result["calls"]["export_write"]["calls"], 4)
        gap = result["gaps"][0]["overlap_ns"]
        self.assertEqual(gap["journal_fsync"], [110_000_000] * 2)
        self.assertEqual(gap["switch_fsync"], [13, 13])
        self.assertEqual(gap["export_write"], [2, 12])
        self.assertIn("Paced", io.render(result, "Paced"))

    def test_small_gaps_and_grouped_acks(self):
        self.writer[2:6] = [event(42, 43, 0, 24084), event(44, 50, 1)]
        self.run["samples"][0].update(high=4, end_ns=110_000_060)
        self.run["samples"][1].update(end_ns=110_000_070)
        result = self.replay()
        self.assertEqual(result["gaps_over_100ms"], 0)
        self.assertEqual(result["gaps"][0]["gap_ns"], 10)
        self.assertEqual(result["calls"]["journal_fsync"]["calls"], 1)

    def test_bytes_and_barriers(self):
        for rows, index in ((self.writer, 2), (self.writer, 7), (self.export, 0), (self.export, 3)):
            removed = rows.pop(index)
            with self.assertRaises(ValueError):
                self.replay()
            rows.insert(index, removed)

    def test_payload_sync_intervals_and_tail(self):
        # Three padded pages. Short writes split the first interval and
        # only that interval includes the 80-byte header.
        def rows(lengths):
            segment = [event(17, 18, io.WRITE, 80)]
            for length in lengths:
                segment.extend([event(20, 20, io.WRITE, length), event(20, 20, io.FILE)])
            trace = self.export[:1] + segment + self.export[3:]
            return io.validate(io.parse(encode(trace)))

        four = 4 << 20
        eight = 8 << 20
        tail = 3 * 3072000 - eight
        io.verify_export(rows([four, four, tail]), 513, four)
        io.verify_export(rows([eight, tail]), 768, eight)
        io.verify_export(rows([3072000]), 1, four)
        for lengths in ([four - 80, four, tail + 80], [four, four + 1, tail - 1],
                        [eight, tail], [four, four, tail - 1, 1], [four, four]):
            with self.subTest(lengths=lengths), self.assertRaises(ValueError):
                io.verify_export(rows(lengths), 513, four)
        with self.assertRaises(ValueError):
            io.verify_export(rows([four, four, tail]), 513)
        with self.assertRaises(ValueError):
            io.verify_export(rows([3072000]), 1, 16 << 20)

    def test_full_size_sync_counts(self):
        # 750 MiB payload. Feed independently calculated intervals to
        # check both exact and partial final intervals. A sync at the
        # exact end must be the final barrier, never a duplicate.
        mib = 1 << 20
        for limit, count, tail in ((1, 749, 1), (2, 374, 2), (4, 187, 2), (8, 93, 6)):
            with self.subTest(interval=limit):
                trace = [self.export[0], event(17, 18, io.WRITE, 80)]
                for size in [limit] * count + [tail]:
                    trace.extend([event(20, 20, io.WRITE, size * mib), event(20, 20, io.FILE)])
                io.verify_export(trace + self.export[3:], 65536, limit * mib)
                with self.assertRaises(ValueError):
                    io.verify_export(trace + self.export[2:], 65536, limit * mib)
                with self.assertRaises(ValueError):
                    io.verify_export(trace[:-1] + self.export[3:], 65536, limit * mib)

    def test_no_ack_before_sync(self):
        self.run["samples"][1]["end_ns"] = 100
        with self.assertRaises(ValueError):
            self.replay()

    def test_no_ack_before_switch(self):
        self.run["samples"][1]["end_ns"] = 110_000_040
        with self.assertRaises(ValueError):
            self.replay()

    def test_bad_trace(self):
        raw = encode(self.writer)
        for broken in (raw[:10], raw[:-1], raw + b"x", b"test" + raw[4:]):
            with self.assertRaises(ValueError):
                io.parse(broken)
        parsed = io.parse(raw)
        parsed["end_ns"] += 1
        with self.assertRaises(ValueError):
            io.validate(parsed)
        self.export[1][2] = 31
        with self.assertRaises(ValueError):
            self.replay()
        self.writer[1][0] = 3
        with self.assertRaises(ValueError):
            io.validate(io.parse(encode(self.writer)))


if __name__ == "__main__":
    unittest.main()
