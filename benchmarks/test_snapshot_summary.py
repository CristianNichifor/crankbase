# SPDX-License-Identifier: Apache-2.0
"""Check the scorecard against the archived two-batch snapshot."""

from pathlib import Path
import unittest

if __package__:
    from . import summary
else:
    import summary


class SnapshotSummaryTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "docs/evidence/mvp-3ef4fac.json"
        self.data = summary.load_json(path)
        self.scan = {"builds": {"engine": self.data["engine"]}, "compiler": self.data["compiler"],
                     "profile": "chunk", "rows": 65_537}

    def test_persisted_scan(self):
        result = summary.render_snapshot(self.data, self.scan)
        self.assertIn("65,537", result)
        self.assertIn("Load and sync", result)

    def test_retry_changed(self):
        self.data["snapshots"]["retry"]["generation"] += 1
        with self.assertRaisesRegex(ValueError, "retry changed"):
            summary.render_snapshot(self.data, self.scan)

    def test_wrong_result(self):
        for sample in self.data["samples"]:
            if sample["stage"] == "after_retry_65537_checksum":
                sample["stdout"] = "0\\n"
        with self.assertRaisesRegex(ValueError, "oracle"):
            summary.render_snapshot(self.data, self.scan)

    def test_incomplete_recovery(self):
        first = "row first events=DFDWFRDDWFWFRDD cases=51\n"
        with self.assertRaises(ValueError):
            summary.render_recovery("Row", first)
        result = summary.render_recovery("Row", first + "row second events=DWFWFRDD cases=28\n")
        self.assertIn("79 injected", result)
