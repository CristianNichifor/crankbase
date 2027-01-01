# SPDX-License-Identifier: Apache-2.0
"""Synthetic receipt tests for the matched integer benchmark driver."""

import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import integer_pair, integer_receipt
else:
    import integer_pair
    import integer_receipt

HEAD = "1" * 40
BASELINE = "2" * 40
COMPILER = "3" * 40
PLATFORM = "synthetic-platform"
HOST = "synthetic-host"


def child(engine, build_id, multiplier, run_id="42", attempt="1"):
    cases = []
    for index, expected in enumerate(integer_receipt.expected_cases()):
        cases.append({**expected, "ns": (index + 10) * multiplier})
    raw = integer_receipt.serialize_csv(cases)
    return {
        "profile": "integer-scan", "schema": 1, "engine": engine, "compiler": COMPILER,
        "run_id": run_id, "attempt": attempt, "platform": PLATFORM,
        "binary_sha256": build_id * 64, "scanner_sha256": "a" * 64,
        "csv_sha256": integer_pair.sha256(raw).hexdigest(), "rows": integer_receipt.ROWS,
        "trials": integer_receipt.TRIALS, "iterations": integer_receipt.ITERATIONS,
        "cases": cases,
    }


def fixture():
    children = [child(BASELINE, "b", 2), child(HEAD, "c", 1),
                child(HEAD, "c", 1), child(BASELINE, "b", 2)]
    return {
        "profile": "integer-scan-pair", "schema": 1, "engine": HEAD,
        "baseline": BASELINE, "compiler": COMPILER, "run_id": "42", "attempt": "1",
        "host": HOST, "platform": PLATFORM,
        "binaries": {"baseline": "b" * 64, "head": "c" * 64},
        "order": list(integer_pair.ORDER),
        "runs": [{"role": role, "host": HOST, "receipt": item}
                 for role, item in zip(integer_pair.ORDER, children, strict=True)],
    }


class IntegerPairTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("GITHUB_RUN_ID", None)
        os.environ.pop("GITHUB_RUN_ATTEMPT", None)

    def test_synthetic_abba_receipt_replays_and_reports_14_samples_per_cell(self):
        receipt = fixture()
        self.assertIs(integer_pair.verify(receipt, HEAD, BASELINE, COMPILER), receipt)
        medians = integer_pair.sample_medians(receipt)
        self.assertEqual(len(medians), 12)
        for result in medians.values():
            self.assertEqual(result["baseline"], result["head"] * 2)
        output = integer_pair.render(receipt, HEAD, BASELINE, COMPILER)
        self.assertIn("baseline, head, head, baseline (ABBA)", output)
        self.assertIn("14 samples per dataset/mode", output)
        self.assertIn("Baseline median ns/block", output)
        self.assertIn("synthetic in-process microbenchmarks", output)

    def test_rejects_identity_order_host_and_receipt_mutations(self):
        mutations = [
            (lambda r: r.update(engine="4" * 40), "wrong engine"),
            (lambda r: r.update(baseline="5" * 40), "wrong baseline"),
            (lambda r: r.update(compiler="6" * 40), "wrong compiler"),
            (lambda r: r.update(order=["head", "baseline", "baseline", "head"]), "ABBA"),
            (lambda r: r["runs"][2].update(role="baseline"), "ABBA position"),
            (lambda r: r["runs"][0].update(host="other-host"), "different hosts"),
            (lambda r: r["runs"][1]["receipt"].update(run_id="99"), "run identity"),
            (lambda r: r["runs"][2]["receipt"].update(binary_sha256="d" * 64), "binary changed"),
            (lambda r: r["runs"][1]["receipt"].update(scanner_sha256="e" * 64), "scanner changed"),
            (lambda r: r["runs"][1]["receipt"]["cases"][0].update(ns=0), "invalid time"),
            (lambda r: r["runs"][3]["receipt"]["cases"].pop(), "incomplete scanner cases"),
        ]
        for mutate, message in mutations:
            with self.subTest(message=message):
                receipt = copy.deepcopy(fixture())
                mutate(receipt)
                with self.assertRaisesRegex(ValueError, message):
                    integer_pair.verify(receipt, HEAD, BASELINE, COMPILER)

    def test_rejects_environment_identity_mismatch(self):
        receipt = fixture()
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "different"}):
            with self.assertRaisesRegex(ValueError, "run_id"):
                integer_pair.verify(receipt, HEAD, BASELINE, COMPILER)
        with patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "2"}):
            with self.assertRaisesRegex(ValueError, "attempt"):
                integer_pair.verify(receipt, HEAD, BASELINE, COMPILER)

    def test_cli_renders_synthetic_receipt_without_collecting(self):
        receipt = fixture()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "pair.json"
            path.write_text(__import__("json").dumps(receipt))
            with patch("sys.stdout") as output:
                integer_pair.main(["--engine", HEAD, "--baseline", BASELINE,
                                   "--compiler", COMPILER, "--receipt", str(path)])
            rendered = "".join(call.args[0] for call in output.write.call_args_list
                               if call.args)
            self.assertIn("Matched integer range scan comparison", rendered)
            self.assertIn("Receipt SHA-256", rendered)


if __name__ == "__main__":
    unittest.main()
