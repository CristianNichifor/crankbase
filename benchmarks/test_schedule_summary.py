# SPDX-License-Identifier: Apache-2.0
"""The historical scheduled invocation must never relax dev proof replay."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest

import summary


ARCHIVE = Path(__file__).resolve().parents[1] / "docs/evidence/scorecard-ebc1010"


class ScheduleSummary(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "scorecard"
        shutil.copytree(ARCHIVE, self.root)
        for name in summary.LEGACY_ATTACHMENTS:
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("attachment presence fixture")
        scan = summary.load_json(ARCHIVE / "evidence.json")
        self.env = dict(summary.LEGACY_SCHEDULE, ENGINE_REV=scan["builds"]["engine"]["commit"],
                        COMPILER_REV=scan["compiler"]["commit"], RUNNER_TEMP=str(self.root))

    def test_only_exact_scheduled_invocation_uses_the_archived_contract(self):
        report = summary.cli_report(self.root, True, self.env)
        self.assertIn("Partial compatibility", report)
        self.assertIn("82 Column and 79 Row", report)
        self.assertIn("no sealed dev proof", report)
        self.assertNotIn("GB/s", report)
        for key in summary.LEGACY_SCHEDULE:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "missing row-store/session"):
                summary.cli_report(self.root, True, dict(self.env, **{key: "changed"}))
        with self.assertRaisesRegex(ValueError, "missing row-store/session"):
            summary.render_directory(ARCHIVE, ci=True)

    def test_archived_replays_inherit_schedule_without_using_legacy_inventory(self):
        for root in (self.root, ARCHIVE):
            with self.subTest(root=root):
                report = summary.cli_report(root / "full", True, self.env)
                self.assertIn("100,000,000 rows", report)
                self.assertNotIn("Partial compatibility", report)
        for temp in (None, "", str(self.root.parent), str(self.root / "other")):
            env = dict(self.env, RUNNER_TEMP=temp)
            if temp is None:
                del env["RUNNER_TEMP"]
            with self.subTest(temp=temp), self.assertRaisesRegex(ValueError, "missing row-store/session"):
                summary.cli_report(self.root, True, env)

    def test_all_legacy_inputs_remain_mandatory(self):
        root = self.root
        for name in ("evidence.json", "row-store/latency.json", "mvp.json", "appends.json",
                     "row-store/recovery.txt", "loader/recovery.txt", *summary.LEGACY_ATTACHMENTS):
            path = root / name
            data = path.read_bytes()
            path.unlink()
            with self.subTest(name=name), self.assertRaises(ValueError):
                summary.cli_report(root, True, self.env)
            path.write_bytes(data)
        (root / "service.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "mixed"):
            summary.cli_report(root, True, self.env)

    def test_run_revisions_profiles_and_trace_counts_are_bound(self):
        for key in ("ENGINE_REV", "COMPILER_REV"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "mismatched"):
                summary.cli_report(self.root, True, dict(self.env, **{key: "0" * 40}))
        root = self.root
        path = root / "appends.json"
        data = summary.load_json(path)
        data["profile"] = "matrix"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "unexpected scheduled"):
            summary.cli_report(root, True, self.env)
        shutil.copyfile(ARCHIVE / "appends.json", path)
        trace = root / "loader/recovery.txt"
        trace.write_text(trace.read_text().replace("cases=41", "cases=99"))
        with self.assertRaisesRegex(ValueError, "expected 41"):
            summary.cli_report(root, True, self.env)
