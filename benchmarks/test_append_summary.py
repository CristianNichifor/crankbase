# SPDX-License-Identifier: Apache-2.0
"""Focused tests for append summary evidence validation and rendering."""

import copy
import json
from pathlib import Path
import unittest

if __package__:
    from .append_summary import COLUMNS, MATRIX, PAGE_BYTES, ROW_BYTES, SMOKE, render_appends
    from .oracle import expected
else:
    from append_summary import COLUMNS, MATRIX, PAGE_BYTES, ROW_BYTES, SMOKE, render_appends
    from oracle import expected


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
        sequence = segments + 1

        def sample(stage, elapsed, stdout, fs_outputs=0, rss=4096):
            return {"stage": stage, "elapsed_ns": elapsed, "stdout": stdout,
                    "fs_outputs": fs_outputs, "peak_rss_kib": rss, "fs_inputs": 0}

        scan = expected(prior + added).decode("ascii")
        return {
            "axis": axis, "round": round_no, "prior_rows": prior,
            "prior_segments": segments, "append_rows": added,
            "logical_bytes": logical, "pages": pages,
            "padding_bytes": pages * PAGE_BYTES - logical,
            "snapshot_bytes": snapshot, "prior_payload_bytes": prior * ROW_BYTES,
            "net_growth_bytes": snapshot - before, "manifest_sha256": "a" * 64,
            "files": files,
            "samples": [
                sample("prepare", 10, "1\n", 6016, 5000) for _ in range(segments)
            ] + [
                sample("append", round_no * 1_000_000, f"{sequence}\n", 6016, 7500),
                sample("retry", round_no * 2_000_000, f"{sequence}\n", 0, 7500),
                sample("reopen_and_scan_after_append", round_no * 3_000_000, scan, 0, 4500),
                sample("reopen_and_scan_after_retry", round_no * 4_000_000, scan, 0, 4600),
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
        return {
            "profile": profile, "columns": COLUMNS, "cases": cases,
            "builds": {
                "loader": {"bytes": 104048, "flags": ["--memory-limit", "8MiB"]},
                "reader": {"bytes": 71048, "flags": ["--memory-limit", "4MiB"]},
            },
        }

    def test_smoke_renders_amplification_io_and_reopen_metrics(self):
        markdown = render_appends(self.evidence())
        self.assertIn("Persisted append costs (smoke)", markdown)
        self.assertIn("Append amplification is net file growth divided by logical append payload", markdown)
        self.assertIn("OS output operations", markdown)
        self.assertIn("fs_outputs append / retry", markdown)
        self.assertIn("Retry output", markdown)
        self.assertIn("Reopen after append ms / RSS KiB", markdown)
        self.assertIn("`2`", markdown)
        self.assertIn("3.000 / 4,500", markdown)
        self.assertIn("Retry output matches append output", markdown)
        self.assertIn("Loader 104,048 B / 8MiB, Reader 71,048 B / 4MiB", markdown)
        self.assertEqual(markdown.count("\n| "), 12)

    def test_matrix_requires_all_sixteen_groups_and_three_rounds(self):
        markdown = render_appends(self.evidence("matrix"))
        self.assertIn("Persisted append costs (matrix)", markdown)
        self.assertEqual(markdown.count("\n| "), 36)

    def test_duplicate_or_missing_round_fails(self):
        evidence = self.evidence("matrix")
        evidence["cases"].append(copy.deepcopy(evidence["cases"][0]))
        with self.assertRaisesRegex(ValueError, "duplicate append round"):
            render_appends(evidence)
        evidence = self.evidence()
        evidence["cases"].pop()
        with self.assertRaisesRegex(ValueError, "missing groups or rounds"):
            render_appends(evidence)

    def test_physical_shape_and_manifest_are_checked(self):
        evidence = self.evidence()
        evidence["cases"][0]["files"]["s0000000000000002"] += 1
        with self.assertRaisesRegex(ValueError, "file lengths or growth"):
            render_appends(evidence)
        evidence = self.evidence()
        evidence["cases"][0]["manifest_sha256"] = "bad"
        with self.assertRaisesRegex(ValueError, "manifest digest"):
            render_appends(evidence)

    def test_retry_and_reopen_equality_are_checked(self):
        evidence = self.evidence()
        evidence["cases"][0]["samples"][2]["stdout"] = "9\n"
        with self.assertRaisesRegex(ValueError, "acknowledgements"):
            render_appends(evidence)
        evidence = self.evidence()
        evidence["cases"][0]["samples"][-1]["stdout"] = "wrong"
        with self.assertRaisesRegex(ValueError, "reopen scan outputs"):
            render_appends(evidence)

    def test_checked_in_receipt_fixture(self):
        paths = [Path(__file__).resolve().parents[1] / "docs/evidence/appends-3cedf98.json"]
        for path in paths:
            with self.subTest(path=path):
                rendered = render_appends(json.loads(path.read_text()))
                self.assertIn("Amplification", rendered)
                self.assertIn("<details>", rendered)
                self.assertIn("fs_outputs append / retry", rendered)


if __name__ == "__main__":
    unittest.main()
