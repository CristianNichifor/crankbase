# SPDX-License-Identifier: Apache-2.0
"""Validation tests for instrumented scan timing evidence."""

import unittest

if __package__:
    from .oracle import expected
    from .timed import parse_output, render
else:
    from oracle import expected
    from timed import parse_output, render


class TimedEvidence(unittest.TestCase):
    def test_parse_canonical_output_and_three_decimal_timings(self):
        output = expected(1) + b"12\n23\n45\n"
        self.assertEqual(parse_output(output, 1), (12, 23, 45))

    def test_parse_rejects_noncanonical_scan_and_bad_timing_shape(self):
        canonical = expected(1)
        for output in (canonical + b"12\n23\n45", canonical + b"12\n23\n45\nextra\n",
                       canonical + b"12\n-23\n45\n", canonical + b"12\n23x\n45\n",
                       canonical[:-1] + b"0\n12\n23\n45\n",
                       canonical + b"20\n30\n40\n"):
            with self.subTest(output=output[-20:]):
                with self.assertRaises(ValueError):
                    parse_output(output, 1)

    def test_render_validates_rates_and_formats_markdown(self):
        timing = {"logical_bytes": 24_000, "generation_ns": 10,
                  "scan_only_ns": 20, "total_ns": 35, "process_wall_ns": 90,
                  "scan_only_gb_s": 24_000 / 20}
        rendered = render(timing, 24_000)
        self.assertIn("| 0.000 | 0.000 | 0.000 | 1200.000 | 0.000 |", rendered)
        timing["scan_only_gb_s"] = 0
        with self.assertRaises(ValueError):
            render(timing, 24_000)

    def test_render_rejects_inconsistent_total(self):
        timing = {"logical_bytes": 1, "generation_ns": 10, "scan_only_ns": 20,
                  "total_ns": 29, "process_wall_ns": 30, "scan_only_gb_s": 0.05}
        with self.assertRaises(ValueError):
            render(timing, 1)


if __name__ == "__main__":
    unittest.main()
