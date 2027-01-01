# SPDX-License-Identifier: Apache-2.0
import unittest

from export_pressure import pressure, render


class ExportPressure(unittest.TestCase):
    def setUp(self):
        self.run = dict(start_ns=100, samples=[
            dict(due_ns=a, send_ns=b, submitted_ns=c, end_ns=d)
            for a, b, c, d in [(0, 1, 2, 60), (0, 4, 6, 20), (10, 13, 30, 40), (40, 45, 50, 60)]])
        self.files = [(110, 140), (150, 160), (170, 180)]

    def test_schedule_and_submissions_are_distinct(self):
        r = pressure(self.run, self.files)
        self.assertEqual((r["peak_due"], r["peak_submitted"], r["drain_ns"]), (3, 2, 20))
        segment, index, manifest = r["barriers"]
        self.assertEqual(segment["before"], dict(due=2, submitted=2, replies=0))
        self.assertEqual(segment["after"], dict(due=2, submitted=2, replies=1))
        self.assertEqual(index["progress"], 0)
        self.assertEqual(manifest["before"], dict(due=0, submitted=0, replies=4))

    def test_tied_clocks_and_partial_driver_submission(self):
        r = pressure(self.run, [(120, 140), (140, 150), (160, 161)])
        a, b, c = r["barriers"]
        self.assertEqual([a["progress"], b["progress"], c["progress"]], [1, 1, 2])
        self.assertEqual(a["before"], dict(due=3, submitted=2, replies=0))
        self.assertEqual(b["after"], dict(due=2, submitted=1, replies=2))

    def test_periodic_barriers_keep_all_evidence(self):
        r = pressure(self.run, [(101, 102), (103, 107), *self.files])
        self.assertEqual(len(r["barriers"]), 5)
        self.assertIn("longest of 2 periodic", "\n".join(render(r)))
        self.assertEqual(r["barriers"][-3]["file"], "segment")

    def test_invalid_schedule_or_incomplete_publication(self):
        with self.assertRaises(ValueError):
            pressure(self.run, self.files[:2])
        for bad in (-1, 61, True):
            self.run["samples"][0]["submitted_ns"] = bad
            with self.assertRaises(ValueError):
                pressure(self.run, self.files)
