# SPDX-License-Identifier: Apache-2.0
"""Exercise per-method discovery evidence without running native programs."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from . import unit_report
else:
    import unit_report


def report(cls):
    return unit_report.run(unittest.defaultTestLoader.loadTestsFromTestCase(cls), io.StringIO())


class Discovery(unittest.TestCase):
    def test_skip_reasons_and_subtests(self):
        class Example(unittest.TestCase):
            def test_ok(self):
                pass

            @unittest.skip("needs native loader")
            def test_native(self):
                pass

            def test_partial(self):
                with self.subTest(row=1):
                    self.skipTest("missing input")
                with self.subTest(row=2):
                    pass

        data = report(Example)
        self.assertTrue(data["success"])
        self.assertEqual(data["counts"], {"discovered": 3, "passed": 1, "skipped": 2})
        native, passed, partial = data["cases"]
        self.assertEqual(native["id"], Example("test_native").id())
        self.assertEqual(native["details"][0]["reason"], "needs native loader")
        self.assertEqual(passed["status"], "passed")
        self.assertIn("row=1", partial["details"][0]["id"])
        self.assertIn("1 passed · 2 skipped", unit_report.render(data))

    def test_failed_subtests_count_once(self):
        class Example(unittest.TestCase):
            def test_mixed(self):
                with self.subTest(row=0):
                    self.skipTest("optional")
                for row in (1, 2):
                    with self.subTest(row=row):
                        self.fail("mismatch")

        data = report(Example)
        self.assertFalse(data["success"])
        self.assertEqual(data["counts"], {"discovered": 1, "failed": 1})
        self.assertEqual(len(data["cases"][0]["details"]), 3)

    def test_fixture_error_does_not_count_as_executed_method(self):
        class Broken(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise ValueError("fixture failed")

            def test_absent(self):
                pass

        data = report(Broken)
        self.assertFalse(data["success"])
        self.assertEqual(data["counts"], {"discovered": 1, "not_run": 1})
        self.assertIn("fixture failed", data["fixtures"][0]["reason"])

    def test_empty_or_duplicate_inventory_fails(self):
        self.assertFalse(unit_report.run(unittest.TestSuite(), io.StringIO())["success"])

        class Example(unittest.TestCase):
            def test_ok(self):
                pass

        suite = unittest.TestSuite([Example("test_ok"), Example("test_ok")])
        self.assertFalse(unit_report.run(suite, io.StringIO())["success"])


class NativeEvidence(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "native.jsonl"

    def invoke(self, name, variant="", skip=False, capture=True):
        script = self.root / f"{name}.py"
        script.write_text("""
import unittest
from unit_report import native_main

class Native(unittest.TestCase):
    def test_one(self):
        if SKIP:
            self.skipTest("missing binary")

if __name__ == "__main__":
    result = native_main(argv=[__file__], exit=False)
    print(result.result.testsRun)
""".replace("SKIP", str(skip)))
        env = dict(os.environ, PYTHONPATH=str(Path(unit_report.__file__).parent),
                   NATIVE_RESULTS=str(self.path) if capture else "")
        return subprocess.run([sys.executable, script, variant], env=env, text=True,
                              capture_output=True, timeout=30)

    def deferred(self, module):
        return dict(unit_report.identity(), cases=[{"id": module + ".Native.test_one",
                                                   "status": "skipped"}])

    def test_no_capture_preserves_cli_but_ci_rejects_skips(self):
        local = self.invoke("test_row", skip=True, capture=False)
        self.assertEqual(local.returncode, 0, local.stderr)
        self.assertEqual(local.stdout, "1\n")
        self.assertNotEqual(self.invoke("test_row", skip=True).returncode, 0)
        self.assertFalse(self.path.exists())

    def test_both_vector_invocations_required_and_count_once(self):
        units = self.deferred("test_vector")
        free = self.invoke("test_vector", "free")
        self.assertEqual(free.returncode, 0, free.stderr)
        with self.assertRaisesRegex(ValueError, "missing native"):
            unit_report.validate_native(units, self.path)
        hosted = self.invoke("test_vector", "hosted")
        self.assertEqual(hosted.returncode, 0, hosted.stderr)
        self.assertEqual(unit_report.validate_native(units, self.path), 1)
        self.invoke("test_vector", "hosted")
        with self.assertRaisesRegex(ValueError, "unexpected native"):
            unit_report.validate_native(units, self.path)

    def test_reject_stale_skipped_or_substituted_results(self):
        units = self.deferred("test_row")
        result = self.invoke("test_row")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(unit_report.validate_native(units, self.path), 1)
        data = json.loads(self.path.read_text())
        for patch in ({"attempt": "stale"}, {"skipped": ["bad"]},
                      {"passed": ["test_row.Native.test_other"]}, {"passed": data["passed"] * 2}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.path.write_text(json.dumps({**data, **patch}))
                unit_report.validate_native(units, self.path)
