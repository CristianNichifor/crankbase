# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the archived persistent Row session scorecard."""

import copy
import json
from pathlib import Path
import unittest

if __package__:
    from . import session_summary
else:
    import session_summary

EVIDENCE = Path(__file__).resolve().parents[1] / "docs/evidence/row-b64397b"


class SessionSummaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.session = json.loads((EVIDENCE / "session.json").read_text())
        cls.latency = json.loads((EVIDENCE / "latency.json").read_text())
        cls.recovery = (EVIDENCE / "session-recovery.txt").read_text()

    def test_archived_session_and_fresh_writer_render(self):
        markdown = session_summary.render(self.session, self.latency)
        self.assertIn("## Persistent Row writer", markdown)
        self.assertIn("| 1 |", markdown)
        self.assertIn("| 4 |", markdown)
        self.assertIn("| 16 |", markdown)
        self.assertIn("Frames/s", markdown)
        self.assertIn("2,927", markdown)
        self.assertIn("Every group was retried", markdown)

    def test_session_and_fresh_store_must_match(self):
        fresh = copy.deepcopy(self.latency)
        fresh["store_sha256"]["ROW.WAL"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "differ in revisions or committed bytes"):
            session_summary.render(self.session, fresh)

    def test_mismatched_group_store_fails(self):
        data = copy.deepcopy(self.session)
        data["groups"][1]["store"]["wal_bytes"] += 1
        with self.assertRaisesRegex(ValueError, "inconsistent session group count or committed store"):
            session_summary.render(data)

    def test_incorrect_sequence_fails(self):
        data = copy.deepcopy(self.session)
        data["groups"][0]["groups"][1]["retry_sequence"] += 1
        with self.assertRaisesRegex(ValueError, "wrong session sequence or request size"):
            session_summary.render(data)

    def test_inconsistent_timing_summary_fails(self):
        data = copy.deepcopy(self.session)
        data["groups"][0]["warmed_ack_ns"]["p50_ns"] += 1
        with self.assertRaisesRegex(ValueError, "session statistics differ from raw samples"):
            session_summary.render(data)

    def test_archived_recovery_trace_is_present(self):
        self.assertRegex(self.recovery,
                         r"^session groups=2 first_events=\S+ second_events=\S+ second_fault_cases=25\n$")


if __name__ == "__main__":
    unittest.main()
