# SPDX-License-Identifier: Apache-2.0
"""Exercise offline verification with an archived generated scan."""

import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import proof


class ProofTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        source = Path(__file__).resolve().parents[1] / "docs/evidence/scorecard-ebc1010/full/evidence.json"
        self.path = self.root / "evidence.json"
        shutil.copyfile(source, self.path)
        scan = proof.load_json(source)
        env = dict(ENGINE_REV=scan["builds"]["engine"]["commit"], COMPILER_REV=scan["compiler"]["commit"],
                   PROFILE="full", GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="2",
                   GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REPOSITORY="CristianNichifor/crankbase")
        with patch.dict(os.environ, env, clear=True):
            proof.process(self.root, "benchmark")
        self.meta = proof.load_json(self.root / "proof.json")

    def test_bind_download_to_run(self):
        self.assertIn("attempt 2", proof.process(self.root, expected={"run_id": "123", "attempt": "2"}))
        for key in ("run_id", "attempt", "engine", "compiler", "profile"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                proof.process(self.root, expected={key: "wrong"})

    def test_changed_bytes_even_when_json_is_equivalent(self):
        with self.path.open("a") as out:
            out.write(" ")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            proof.process(self.root)

    def test_unexpected_and_missing_files(self):
        extra = self.root / "resident.json"
        extra.write_text("{}")
        with self.assertRaisesRegex(ValueError, "file set"):
            proof.process(self.root)
        extra.unlink()
        self.path.unlink()
        with self.assertRaisesRegex(ValueError, "file set"):
            proof.process(self.root)

    def test_workflow_upload_inventory(self):
        for kind, workflow in (("benchmark", "column"), ("tests", "tests")):
            path = Path(__file__).resolve().parents[1] / f".github/workflows/{workflow}.yml"
            prefix = "${{ runner.temp }}/"
            uploaded = [line.strip()[len(prefix):] for line in path.read_text().splitlines()
                        if line.strip().startswith(prefix)]
            options = list(proof.OPTIONS) if kind == "benchmark" else []
            files = proof.required(dict(self.meta, kind=kind, profile="chunk", options=options))
            self.assertCountEqual(uploaded, files | {"proof.json"})

    def test_requested_probes_are_required(self):
        with self.assertRaises(ValueError):
            proof.required(dict(self.meta, options=["databases"]))
        chunk = dict(self.meta, profile="chunk")
        self.assertIn("resident.json", proof.required(chunk))
        for key, name in (("databases", "databases.json"), ("kernel_trials", "trials/trials.json")):
            self.assertNotIn(name, proof.required(chunk))
            self.assertIn(name, proof.required(dict(chunk, options=[key])))
