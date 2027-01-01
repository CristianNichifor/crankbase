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
        self.assertIn("1 failed · 1 cancelled · 1 passed · 1 skipped · 32 not run", run.stdout)
        self.assertIn("CrankBase `aaaaaaaaaaaa` · Crank `bbbbbbbbbbbb`", run.stdout)
        self.assertNotIn("secret", run.stdout)
        rows = [line for line in run.stdout.splitlines() if line.startswith("| ")][2:]
        self.assertEqual(len(rows), len(check_summary.CHECKS))
        self.assertTrue(rows[0].startswith("| Failed | Persisted snapshot"))
        self.assertIn("| Not run | Column formatting", run.stdout)

    def complete_traces(self):
        self.trace("row-store/recovery.txt",
                   "row first events=DFDWFRDDWFWFRDD cases=51\nrow second events=DWFWFRDD cases=28\n")
        self.trace("row-store/session-recovery.txt",
                   "session groups=2 first_events=DFDWFRDDWFWFRDD second_events=WFWFRDD second_fault_cases=25\n")
        self.trace("loader/recovery.txt", "generation=2 events=DWWWFDWFRDD cases=41\n"
                   "generation=1 events=DWWWFDWFRDD cases=41\n")
        self.trace("loader/ingest-recovery.txt", "indexed generation=2 events=DWWWFWFRDDDWFRDD cases=58\n")
        self.trace("indexer/recovery.txt", "index events=WFRDDWFRDD segments=2 cases=34\n")
        self.trace("loader/column-session.txt", "column session events=WWWFWFRDDDWFRDD cases=55\n")
        self.trace("row-store/tcp.txt", "tcp first_events=DFDWFRDDWFWFRDD second_events=WFWFRDD cases=25\nhybrid-tcp first_events=DFDWFRDDWFWFRDD second_events=WFWFRDD cases=25\nupdates-tcp first_events=DFDWFRDDWFWFRDD second_events=WFWFRDD cases=25\n")
        self.trace("hybrid/rotation.txt", "rotation events=FDWWWWFWFDWFWFDRDDUXD cases=77\n")
        self.trace("hybrid/checkpoint-recovery.txt", "checkpoint prior=1 next=17 events=DWFRDD cases=20\n")
        self.trace("row-store/automatic.txt", "automatic events=DWFWFRDD cases=28\n")
        self.trace("hybrid/recovery.txt", "hybrid first events=DFDWFRDDWFWFRDD cases=51\n"
                   "hybrid second events=DWFWFRDD cases=28\n")
        return {key: {"outcome": "success"} for key in check_summary.CHECKS}

    def test_counts_only_completed_recovery_sweeps(self):
        steps = self.complete_traces()
        report = check_summary.render(self.root, steps)
        self.assertIn("36 passed · 612 injected faults verified", report)
        for count in (104, 82, 58, 34, 55, 28, 79, 75, 20):
            self.assertIn(f"| {count} |", report)
        for outcome in ("failure", "cancelled", "skipped"):
            steps["ingest"] = {"outcome": outcome}
            self.assertNotIn("| 58 |", check_summary.render(self.root, steps))

    def test_unavailable_or_partial_traces(self):
        self.trace("loader/recovery.txt", "generation=2 events=DWWWFDWFRDD cases=41\n")
        self.trace("indexer/recovery.txt", "index events=WFRDDWFRDD segments=2 cases=34 extra\n")
        self.trace("row-store/recovery.txt", "row first events=DFDWFRDDWFWFRDD cases=51\n"
                   "row second events=DWFWFRDD cases=28\n")
        self.trace("hybrid/recovery.txt", "hybrid first events=DFDWFRDDWFWFRDD cases=51\n")
        self.trace("row-store/automatic.txt", "automatic events=WFWFRDD cases=0\n")
        steps = {key: {"outcome": "success"} for key in check_summary.TRACES}
        report = check_summary.render(self.root, steps)
        self.assertEqual(report.count("| Unavailable |"), 9)
        self.assertNotIn("injected faults verified", report)
        self.assertIn("| 79 + Unavailable |", report)
        self.assertNotIn("| 41 |", report)
        self.assertNotIn("| 34 |", report)

    def ci(self, steps, status=1, **env):
        receipt = self.root / "checks.json"
        receipt.unlink(missing_ok=True)
        run = subprocess.run([sys.executable, check_summary.__file__, self.root, "--ci", "--receipt", receipt],
                             env={**os.environ, "STEPS_JSON": json.dumps(steps),
                                  "ENGINE_REV": "a" * 40, "COMPILER_REV": "b" * 40, **env},
                             text=True, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, status, run.stderr + run.stdout)
        self.assertIn("## Engine checks", run.stdout)
        report = json.loads(receipt.read_text())
        self.assertEqual(report["passed"], status == 0)
        for error in report["errors"]:
            self.assertIn(error, run.stdout)
        return report

    def test_complete_ci_receipt(self):
        steps = self.complete_traces()
        steps["other"] = {"outcome": "failure"}
        report = self.ci(steps, 0)
        self.assertEqual(report["engine"], "a" * 40)
        self.assertEqual(report["compiler"], "b" * 40)
        self.assertEqual(report["verified_faults"], 612)
        self.assertEqual(set(report["checks"]), set(check_summary.CHECKS))
        row = report["checks"]["row_recovery"]
        self.assertEqual(row["traces"]["row-store/session-recovery.txt"], 25)
        self.assertEqual(row["verified_faults"], 104)
        self.assertEqual(row["name"], check_summary.CHECKS["row_recovery"])
        self.assertEqual(row["outcome"], "success")

    def test_ci_rejects_missing_or_unsuccessful_steps_despite_traces(self):
        steps = self.complete_traces()
        del steps["server"]
        steps["index"] = {"outcome": "failure", "conclusion": "success"}
        steps["ingest"] = {"outcome": "skipped"}
        steps["row"] = {"outcome": "cancelled"}
        report = self.ci(steps)
        self.assertEqual(report["verified_faults"], 612 - 34 - 58)
        for key in ("server", "index", "ingest", "row"):
            self.assertTrue(any(error.startswith(key + " ") for error in report["errors"]))

    def test_ci_rejects_missing_truncated_or_inconsistent_traces(self):
        steps = self.complete_traces()
        (self.root / "row-store/session-recovery.txt").unlink()
        self.trace("loader/recovery.txt", "generation=2 events=DWWWFDWFRDD cases=41\n")
        self.trace("row-store/automatic.txt", "automatic events=DWFWFRDD cases=29\n")
        self.trace("loader/column-session.txt", "column session events=W cases=5\n")
        report = self.ci(steps)
        errors = "\n".join(report["errors"])
        self.assertIn("row-store/session-recovery.txt", errors)
        self.assertIn("expected 2 trace lines", errors)
        self.assertIn("reports 29 cases, expected 28", errors)
        self.assertIn("column-session.txt", errors)
        self.assertEqual(report["verified_faults"], 612 - 104 - 82 - 28 - 55)

    def test_ci_detects_inflated_session_setup_count(self):
        steps = self.complete_traces()
        self.trace("row-store/session-recovery.txt",
                   "session groups=2 first_events=DFDWFRDDWFWFRDD second_events=WFWFRDD second_fault_cases=76\n")
        self.assertIn("expected 25", self.ci(steps)["errors"][0])

    def test_ci_rejects_tcp_setup_count_and_incomplete_checkpoint_sync(self):
        steps = self.complete_traces()
        self.trace("row-store/tcp.txt", "tcp first_events=DFDWFRDDWFWFRDD second_events=WFWFRDD cases=76\nhybrid-tcp first_events=DFDWFRDDWFWFRDD second_events=WFWFRDD cases=25\nupdates-tcp first_events=DFDWFRDDWFWFRDD second_events=WFWFRDD cases=25\n")
        self.trace("hybrid/checkpoint-recovery.txt", "checkpoint prior=1 next=17 events=DWFRD cases=17\n")
        report = self.ci(steps)
        self.assertEqual(report["verified_faults"], 612 - 75 - 20)
        self.assertTrue(any("row-store/tcp.txt" in e and "expected 25" in e for e in report["errors"]))
        self.assertTrue(any("checkpoint-recovery.txt" in e for e in report["errors"]))

    def test_ci_malformed_context_still_produces_evidence(self):
        report = self.ci({}, STEPS_JSON="[", ENGINE_REV="")
        self.assertIn("STEPS_JSON", str(report["errors"]))
        self.assertIn("ENGINE_REV", str(report["errors"]))
        self.assertEqual(report["verified_faults"], 0)
