# SPDX-License-Identifier: Apache-2.0
"""Recheck indexed preparation receipts and reject incorrect comparisons."""

import json
from pathlib import Path
import unittest

from ingest import COLUMNS, ORDER, expected, projected, render


class IngestReceipt(unittest.TestCase):
    def test_new_comparison(self):
        names = ["MANIFEST"] + [f"{kind}{n:016x}" for kind in "sc" for n in (1, 2)]
        data = {"profile": "smoke", "columns": COLUMNS, "binary_sha256": {"nibble": "a" * 64}, "runs": []}
        for mode in ORDER:
            stages = [("load-1", "1\n"), ("load-2", "2\n")]
            if mode == "standalone":
                stages.append(("index", "2\n"))
            prepare = len(stages) * 1_000_000
            stages.extend([("selective", projected(257, COLUMNS - 1).decode()), ("reader", expected(257).decode())])
            samples = [{"stage": stage, "elapsed_ns": 1_000_000, "peak_rss_kib": 1024, "stdout": result}
                       for stage, result in stages]
            data["runs"].append({"mode": mode, "samples": samples, "prepare_ns": prepare,
                                 "sha256": {name: "b" * 64 for name in names}})
        report = render(data)
        self.assertIn("3.000 | 1,024", report)
        self.assertIn("2.000 | 1,024", report)
        trial = data["runs"][2]
        for target, key, wrong in ((trial, "mode", "standalone"), (trial, "prepare_ns", 1),
                                   (trial["samples"][-2], "stdout", "wrong"),
                                   (trial["samples"][1], "elapsed_ns", 0),
                                   (trial["sha256"], names[-1], "0" * 64)):
            with self.subTest(key=key):
                previous = target[key]
                target[key] = wrong
                with self.assertRaises(ValueError):
                    render(data)
                target[key] = previous

    def test_hosted_baseline(self):
        path = Path(__file__).resolve().parents[1] / "docs/evidence/ingest-f04478a.json"
        data = json.loads(path.read_text())
        self.assertEqual(data["engine"]["commit"], "f04478a5e96a96452b1a5fd9e4cf8e9e0e9dec90")
        self.assertEqual(data["profile"], "chunk")
        self.assertIn("First projection", render(data))

    def test_hosted_crc_comparison(self):
        path = Path(__file__).resolve().parents[1] / "docs/evidence/ingest-54e70ef.json"
        data = json.loads(path.read_text())
        self.assertEqual(data["engine"]["commit"], "54e70ef906db9fe6edf348c20f5679ce9b333563")
        self.assertEqual(data["profile"], "chunk")
        report = render(data)
        for value in ("5807.084", "5583.970", "117.048"):
            self.assertIn(value, report)
