# SPDX-License-Identifier: Apache-2.0
"""Exercise the engine checks summary with partial and complete Actions runs."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from . import check_summary
else:
    import check_summary


class EngineChecks(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def trace(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)

    def test_outcome_precedes_conclusion_and_failed_checks_come_first(self):
        steps = {"row": {"outcome": "skipped"}, "scan": {"outcome": "success"},
                 "persist": {"outcome": "failure", "conclusion": "success"},
                 "append": {"outcome": "cancelled"}, "secret": {"outcome": "success"}}
        run = subprocess.run([sys.executable, check_summary.__file__, self.root],
                             env={**os.environ, "STEPS_JSON": json.dumps(steps),
                                  "ENGINE_REV": "a" * 40, "COMPILER_REV": "b" * 40},
                             text=True, capture_output=True, check=True, timeout=30)
        self.assertIn("1 failed · 1 cancelled · 1 passed · 1 skipped · 17 not run", run.stdout)
        self.assertIn("CrankBase `aaaaaaaaaaaa` · Crank `bbbbbbbbbbbb`", run.stdout)
        self.assertNotIn("secret", run.stdout)
        rows = [line for line in run.stdout.splitlines() if line.startswith("| ")][2:]
        self.assertEqual(len(rows), 21)
        self.assertTrue(rows[0].startswith("| Failed | Persisted snapshot"))
        self.assertIn("| Not run | Column formatting", run.stdout)

    def test_counts_only_completed_recovery_sweeps(self):
        self.trace("row-store/recovery.txt",
                   "row first events=DFDWFRDDWFWFRDD cases=51\nrow second events=DWFWFRDD cases=28\n")
        self.trace("row-store/session-recovery.txt",
                   "session groups=2 first_events=DFDWFRDDWFWFRDD second_events=WFWFRDD second_fault_cases=25\n")
        self.trace("loader/recovery.txt", "generation=2 events=DWWWFDWFRDD cases=41\n"
                   "generation=1 events=DWWWFDWFRDD cases=41\n")
        self.trace("loader/ingest-recovery.txt", "indexed generation=2 events=DWWWFWFRDDWFRDD cases=56\n")
        self.trace("indexer/recovery.txt", "index events=WFRDDWFRDD segments=2 cases=34\n")
        self.trace("loader/column-session.txt", "column session events=WWWFWFRDDDWFRDD cases=55\n")
        self.trace("row-store/automatic.txt", "automatic events=WFWFRDD cases=25\n")
        self.trace("hybrid/recovery.txt", "hybrid first events=DFDWFRDDWFWFRDD cases=51\n"
                   "hybrid second events=DWFWFRDD cases=28\n")
        steps = {key: {"outcome": "success"} for key in check_summary.CHECKS}
        report = check_summary.render(self.root, steps)
        self.assertIn("21 passed · 435 injected faults verified", report)
        for count in (104, 82, 56, 34, 55, 25, 79):
            self.assertIn(f"| {count} |", report)
        for outcome in ("failure", "cancelled", "skipped"):
            steps["ingest"] = {"outcome": outcome}
            self.assertNotIn("| 56 |", check_summary.render(self.root, steps))

    def test_unavailable_or_partial_traces(self):
        self.trace("loader/recovery.txt", "generation=2 events=DWWWFDWFRDD cases=41\n")
        self.trace("indexer/recovery.txt", "index events=WFRDDWFRDD segments=2 cases=34 extra\n")
        self.trace("row-store/recovery.txt", "row first events=DFDWFRDDWFWFRDD cases=51\n"
                   "row second events=DWFWFRDD cases=28\n")
        self.trace("hybrid/recovery.txt", "hybrid first events=DFDWFRDDWFWFRDD cases=51\n")
        self.trace("row-store/automatic.txt", "automatic events=WFWFRDD cases=0\n")
        steps = {key: {"outcome": "success"} for key in check_summary.TRACES}
        report = check_summary.render(self.root, steps)
        self.assertEqual(report.count("| Unavailable |"), 6)
        self.assertNotIn("injected faults verified", report)
        self.assertIn("| 79 + Unavailable |", report)
        self.assertNotIn("| 41 |", report)
        self.assertNotIn("| 34 |", report)
