# SPDX-License-Identifier: Apache-2.0
"""Check the indexed width smoke workload and receipt invariants."""

import struct
import unittest

import widths


class WidthSmoke(unittest.TestCase):
    def test_request(self):
        rows = widths.records(2)
        data = widths.request(rows)
        self.assertEqual(len(data), 20 + 257 * 16)
        self.assertEqual(struct.unpack_from("<4sHHIQ", data), (b"CBI1", 2, 0, 257, 1))
        self.assertEqual(struct.unpack_from("<QQ", data, 20), (7, 38))
        self.assertEqual(struct.unpack_from("<QQ", data, len(data) - 16), (263, 294))

    def test_report_rechecks_answers_and_dimensions(self):
        cases = []
        for width in widths.WIDTHS:
            answer = widths.expected([widths.records(width)], width - 1).decode()
            samples = [{"stage": stage, "elapsed_ns": 10_000_000, "peak_rss_kib": 4096,
                        "stdout": "1\n" if stage == "loader" else answer}
                       for stage in ("loader", "reader", "selective")]
            cases.append({"width": width, "files": widths.sizes(width), "samples": samples})
        data = {"rows": 257, "cases": cases, "refused_width": 1501}
        report = widths.render(data)
        self.assertIn("| 1,500 | 6,150,252 | 6,068 | 10.000 / 4,096", report)
        first = cases[0]
        for obj, key, invalid in ((data, "refused_width", 1500), (data, "cases", cases[:-1]),
                                  (first["files"], "MANIFEST", 0), (first["samples"][2], "stdout", ""),
                                  (first["samples"][0], "peak_rss_kib", 0)):
            with self.subTest(key=key):
                previous = obj[key]
                obj[key] = invalid
                with self.assertRaises(ValueError):
                    widths.render(data)
                obj[key] = previous
