# SPDX-License-Identifier: Apache-2.0
"""Replay and identity checks for the mixed sparse dictionary receipt."""

from hashlib import sha256
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import realistic_sparse as sparse


ENGINE, COMPILER = "a" * 40, "b" * 40


class SparseReceipt(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, GITHUB_RUN_ID="11", GITHUB_RUN_ATTEMPT="2")
        env.start()
        self.addCleanup(env.stop)
        self.record = dict(schema=1, profile="realistic_sparse", engine=ENGINE, compiler=COMPILER,
                           run_id="11", attempt="2", binary_sha256="f" * 64, mixed=sparse.summary())

    def render(self):
        return sparse.render(self.record, ENGINE, COMPILER)

    def test_receipt_reconciles(self):
        m = self.record["mixed"]
        self.assertIn("6,497,962", self.render())
        self.assertEqual(m["dictionary_blocks"] + m["direct_blocks"], 2400)
        self.assertEqual(m["unique_categories"], 16)
        self.assertEqual(m["unique_variables"], 30509)
        self.assertEqual(m["float_bytes"], 3147144)
        self.assertGreater(m["savings_bytes"], 0)
        self.assertEqual(m["native_bytes"], m["payload_bytes"] + m["metadata_bytes"])
        self.assertEqual(m["savings_bytes"], m["categorical_bytes"] + m["variable_bytes"]
                         - m["literal_bytes"] - m["dictionary_bytes"] - m["dictionary_metadata_bytes"])

    def test_rejects_altered_receipts(self):
        for key, wrong in (("engine", COMPILER), ("compiler", ENGINE), ("schema", True),
                           ("attempt", "1"), ("run_id", "12"), ("unexpected", True),
                           ("binary_sha256", "z" * 64), ("profile", "realistic")):
            with self.subTest(key=key), patch.dict(self.record, {key: wrong}), self.assertRaises(ValueError):
                self.render()
        for key in ("native_bytes", "savings_bytes", "raw_sha256", "compact_sha256",
                    "native_sha256", "dictionary_entries", "metadata_bytes"):
            with self.subTest(key=key), patch.dict(self.record["mixed"], {key: 0}), self.assertRaises(ValueError):
                self.render()
        with patch.dict(self.record["mixed"], direct_blocks=False), self.assertRaises(ValueError):
            self.render()
        with self.assertRaises(ValueError):
            json.loads('{"mixed":{"a":1,"a":2}}', object_pairs_hook=sparse.unique_object)

    def test_native_collection_compares_bytes_before_publication(self):
        wire = sparse._oracle()[0]
        with patch.object(sparse.subprocess, "check_output", return_value=wire):
            record = sparse.collect(Path(__file__), ENGINE, COMPILER)
        self.assertEqual(record["mixed"]["native_sha256"], sha256(wire).hexdigest())
        self.assertEqual(sparse.render(record, ENGINE, COMPILER), self.render())
        for invalid in (wire[:-1], wire + b"x", wire[:-1] + bytes([wire[-1] ^ 1])):
            with patch.object(sparse.subprocess, "check_output", return_value=invalid), self.assertRaises(ValueError):
                sparse.collect(Path(__file__), ENGINE, COMPILER)


if __name__ == "__main__":
    unittest.main()
