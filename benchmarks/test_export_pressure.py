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


class ExportCoverage(unittest.TestCase):
    def measure(self, intervals, begin=90, end=200):
        from export_pressure import coverage
        samples = [dict(due_ns=0, end_ns=20), dict(due_ns=50, end_ns=70)]
        names = ["periodic"] * (len(intervals)-3) + ["segment", "index", "manifest"]
        barriers = [dict(start_ns=a, elapsed_ns=b-a, file=k)
                    for (a, b), k in zip(intervals, names, strict=True)]
        return coverage(dict(start_ns=100, samples=samples), dict(start_ns=begin, end_ns=end), barriers)

    def test_straddling_and_late_syncs(self):
        from export_pressure import render_coverage
        result = self.measure([(95, 102), (110, 125), (149, 151), (170, 175)])
        self.assertEqual((result["covered"], result["total"]), (1, 4))
        self.assertEqual(result["phases"], dict(segment="During arrivals", index="Crossed last wave",
                                                manifest="After last reply"))
        self.assertEqual(result["arrivals_ns"], 50)
        self.assertEqual(result["after_last_reply_ns"], 30)
        self.assertIn("Partial coverage", " ".join(render_coverage(result)))

    def test_endpoints_and_drain(self):
        result = self.measure([(100, 150), (150, 165), (169, 180)])
        self.assertEqual(result["phases"], dict(segment="During arrivals", index="During drain",
                                                manifest="Crossed last reply"))
        self.assertEqual(result["covered"], 1)

    def test_export_after_replies(self):
        result = self.measure([(181, 182), (184, 185), (190, 195)], begin=180)
        self.assertEqual(result["arrivals_ns"], 0)
        self.assertEqual(result["after_last_reply_ns"], 20)

    def test_contained(self):
        from export_pressure import render_coverage
        result = self.measure([(101, 105), (110, 115), (120, 122)], begin=100, end=130)
        self.assertEqual(result["covered"], 3)
        self.assertEqual(result["arrivals_ns"], result["export_ns"])
        self.assertNotIn("Partial coverage", " ".join(render_coverage(result)))
