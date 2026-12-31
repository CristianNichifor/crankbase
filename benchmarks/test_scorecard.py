# SPDX-License-Identifier: Apache-2.0
"""Keep the published CI receipts replayable after the hosted artifacts expire."""

import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs/evidence/scorecard-ebc1010"


class ScorecardTests(unittest.TestCase):
    def replay(self, directory, *options):
        command = [sys.executable, ROOT / "benchmarks/summary.py", *options, directory]
        return subprocess.check_output(command, cwd=ROOT, text=True)

    def test_published_chunk(self):
        # This archive predates session, indexed ingest and width receipts.
        for name in ("row-store/latency.json", "row-store/recovery.txt", "loader/recovery.txt",
                     "mvp.json", "appends.json"):
            self.assertTrue((ARCHIVE / name).is_file(), name)
        scan = json.loads((ARCHIVE / "evidence.json").read_text())
        self.assertIn("timing", scan)
        self.assertEqual(len(scan["peers"]["rounds"]), 6)
        report = self.replay(ARCHIVE)
        for value in ("11.236", "1.608", "82 injected", "79 injected", "256.009×"):
            self.assertIn(value, report)

    def test_full_scan(self):
        report = self.replay(ARCHIVE / "full", "--ci")
        for value in ("100,000,000 rows", "4,436", "98147.145", "107249.140", "11.189"):
            self.assertIn(value, report)

    def test_matrix_uses_same_binaries(self):
        original = json.loads((ARCHIVE / "evidence.json").read_text())
        matrix = json.loads((ARCHIVE / "matrix/evidence.json").read_text())
        self.assertEqual(original["builds"]["engine"]["sha256"], matrix["builds"]["engine"]["sha256"])
        self.assertEqual(original["timing"]["binary_sha256"], matrix["timing"]["binary_sha256"])
        report = self.replay(ARCHIVE / "matrix")
        for value in ("15.781", "304.171 / 298.963"):
            self.assertIn(value, report)
