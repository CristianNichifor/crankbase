# SPDX-License-Identifier: Apache-2.0
"""Focused tests for append matrix shape and Markdown summaries."""

import copy
import unittest

if __package__:
    from .append_summary import COLUMNS, MATRIX, PAGE_BYTES, ROW_BYTES, SMOKE, render_appends
else:
    from append_summary import COLUMNS, MATRIX, PAGE_BYTES, ROW_BYTES, SMOKE, render_appends


class AppendSummaryTests(unittest.TestCase):
    @staticmethod
    def case(axis, prior, segments, added, round_no):
        append_pages = (added + 255) // 256
        pages = prior // 256 + append_pages
        logical = (prior + added) * ROW_BYTES
        manifest = 72 + 32 * (segments + 1)
        prior_segment = 80 + prior // segments // 256 * PAGE_BYTES
        files = {"MANIFEST": manifest}
        files.update({f"s{i:016x}": prior_segment for i in range(1, segments + 1)})
        files[f"s{segments + 1:016x}"] = 80 + append_pages * PAGE_BYTES
        snapshot = sum(files.values())
        before = 72 + 32 * segments + segments * prior_segment
        return {
            "axis": axis, "round": round_no, "prior_rows": prior,
            "prior_segments": segments, "append_rows": added,
            "logical_bytes": logical, "pages": pages,
            "padding_bytes": pages * PAGE_BYTES - logical,
            "snapshot_bytes": snapshot, "prior_payload_bytes": prior * ROW_BYTES,
            "net_growth_bytes": snapshot - before, "files": files,
            "samples": [
                {"stage": "append", "elapsed_ns": round_no * 1_000_000},
                {"stage": "retry", "elapsed_ns": round_no * 2_000_000},
            ],
        }

    def evidence(self, profile="smoke"):
        shapes = SMOKE if profile == "smoke" else MATRIX
        repeats = 1 if profile == "smoke" else 3
        cases = []
        for axis, group in shapes.items():
            for prior, segments, added in group:
                for round_no in range(1, repeats + 1):
                    cases.append(self.case(axis, prior, segments, added, round_no))
        return {"profile": profile, "columns": COLUMNS, "cases": cases}

    def test_smoke_renders_expected_groups_and_medians(self):
        markdown = render_appends(self.evidence())
        self.assertIn("Persisted append costs (smoke)", markdown)
        self.assertIn("| tail | 256 | 1 | 1 | 3,060,000 | 3,072,112 | 1.000 | 2.000 |", markdown)
        self.assertEqual(markdown.count("\n| "), 6)

    def test_matrix_requires_all_sixteen_groups_and_three_rounds(self):
        markdown = render_appends(self.evidence("matrix"))
        self.assertIn("Persisted append costs (matrix)", markdown)
        self.assertEqual(markdown.count("\n| "), 18)

    def test_duplicate_or_missing_round_fails(self):
        evidence = self.evidence("matrix")
        evidence["cases"].append(copy.deepcopy(evidence["cases"][0]))
        with self.assertRaisesRegex(ValueError, "duplicate append round"):
            render_appends(evidence)
        evidence = self.evidence()
        evidence["cases"].pop()
        with self.assertRaisesRegex(ValueError, "missing groups or rounds"):
            render_appends(evidence)

    def test_file_shape_and_net_growth_are_checked(self):
        evidence = self.evidence()
        evidence["cases"][0]["files"]["s0000000000000002"] += 1
        with self.assertRaisesRegex(ValueError, "file lengths or growth"):
            render_appends(evidence)

if __name__ == "__main__":
    unittest.main()
