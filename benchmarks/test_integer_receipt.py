# SPDX-License-Identifier: Apache-2.0
"""Synthetic strict-replay tests for integer scan benchmark receipts."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from . import integer_receipt as receipt
else:
    import integer_receipt as receipt

ENGINE = "1" * 40
COMPILER = "2" * 40


def sample_cases():
    result = []
    for index, expected in enumerate(receipt.expected_cases()):
        result.append({**expected, "ns": 1_000_000 + index * 101})
    return result


def sample_csv(cases=None):
    return receipt.serialize_csv(sample_cases() if cases is None else cases)


def sample_receipt():
    raw = sample_csv()
    return {"profile": "integer-scan", "schema": 1, "engine": ENGINE, "compiler": COMPILER,
            "run_id": os.getenv("GITHUB_RUN_ID"), "attempt": os.getenv("GITHUB_RUN_ATTEMPT"), "platform": "synthetic-test-platform",
            "scanner_sha256": "b" * 64, "binary_sha256": "a" * 64, "csv_sha256": __import__("hashlib").sha256(raw).hexdigest(),
            "rows": receipt.ROWS, "trials": receipt.TRIALS, "iterations": receipt.ITERATIONS,
            "cases": sample_cases()}


class IntegerReceipt(unittest.TestCase):
    def test_independent_dataset_word_counts_and_schedule(self):
        counts = receipt.encoded_word_counts()
        self.assertEqual(counts, {
            "constant": {"plain": 256, "density": 3, "delta": 3},
            "timestamp": {"plain": 256, "density": 75, "delta": 43},
            "clustered": {"plain": 256, "density": 14, "delta": 7},
            "counter": {"plain": 256, "density": 66, "delta": 39},
        })
        cases = receipt.expected_cases()
        self.assertEqual(len(cases), 84)
        self.assertEqual([(case["dataset"], case["trial"], case["mode"]) for case in cases[:6]],
                         [("constant", 0, "plain"), ("constant", 0, "density"),
                          ("constant", 0, "delta"), ("constant", 1, "density"),
                          ("constant", 1, "delta"), ("constant", 1, "plain")])
        self.assertTrue(all(case["iterations"] == 8192 for case in cases))

    def test_csv_parser_strictly_matches_independent_result_oracle(self):
        parsed = receipt.parse_csv(sample_csv())
        self.assertEqual(len(parsed), 84)
        for case, expected in zip(parsed, receipt.expected_cases(), strict=True):
            self.assertEqual({key: case[key] for key in expected}, expected)
            self.assertGreater(case["ns"], 0)
        with self.assertRaisesRegex(ValueError, "header"):
            receipt.parse_csv(b"dataset,mode\n")
        with self.assertRaisesRegex(ValueError, "canonical integer"):
            raw = sample_csv().replace(b",256,0,8192,1000000,", b",0256,0,8192,1000000,", 1)
            receipt.parse_csv(raw)
        with self.assertRaisesRegex(ValueError, "complete LF"):
            receipt.parse_csv(sample_csv().rstrip(b"\n"))

    def test_receipt_replay_and_markdown_output(self):
        data = sample_receipt()
        self.assertIs(receipt.verify(data, ENGINE, COMPILER), data)
        markdown = receipt.render(data, ENGINE, COMPILER)
        self.assertIn("Median ns / block", markdown)
        self.assertIn("Encoded word totals", markdown)
        self.assertIn("1,024", markdown)
        self.assertIn("synthetic in-process microbenchmark", markdown)
        with TemporaryDirectory(prefix="cb-integer-receipt-") as temporary:
            path = Path(temporary) / "integer.json"
            path.write_text(json.dumps(data))
            command = [sys.executable, receipt.__file__, "--engine", ENGINE,
                       "--compiler", COMPILER, "--receipt", str(path)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Median ns / block", result.stdout)

    def test_replay_rejects_timing_or_model_tampering(self):
        mutations = []
        data = sample_receipt()
        changed = deepcopy(data)
        changed["cases"].pop()
        mutations.append(changed)
        changed = deepcopy(data)
        changed["cases"][0]["encoded_words"] += 1
        mutations.append(changed)
        changed = deepcopy(data)
        changed["cases"][0]["total_matches"] += 1
        mutations.append(changed)
        changed = deepcopy(data)
        changed["cases"][0]["digest"] = "0" * 16
        mutations.append(changed)
        changed = deepcopy(data)
        changed["cases"][0]["ns"] = 0
        mutations.append(changed)
        changed = deepcopy(data)
        changed["cases"][0]["ns"] = True
        mutations.append(changed)
        changed = deepcopy(data)
        changed["cases"][1], changed["cases"][2] = changed["cases"][2], changed["cases"][1]
        mutations.append(changed)
        changed = deepcopy(data)
        changed["unexpected"] = True
        mutations.append(changed)
        for corrupted in mutations:
            with self.subTest(first=corrupted.get("cases", [{}])[0]):
                with self.assertRaises(ValueError):
                    receipt.verify(corrupted, ENGINE, COMPILER)
        with self.assertRaisesRegex(ValueError, "compiler"):
            receipt.verify(data, ENGINE, "3" * 40)

    def test_github_identity_is_checked_against_environment(self):
        data = sample_receipt()
        data["run_id"] = "77"
        data["attempt"] = "2"
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "77", "GITHUB_RUN_ATTEMPT": "2"}):
            receipt.verify(data, ENGINE, COMPILER)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "78", "GITHUB_RUN_ATTEMPT": "2"}):
            with self.assertRaisesRegex(ValueError, "run_id"):
                receipt.verify(data, ENGINE, COMPILER)


if __name__ == "__main__":
    from unit_report import native_main

    native_main(argv=[__file__])
