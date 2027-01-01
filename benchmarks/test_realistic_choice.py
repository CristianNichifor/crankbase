# SPDX-License-Identifier: Apache-2.0
"""Check selection costs, native stream identity and receipt replay."""

from hashlib import sha256
import json
import os
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

import realistic_choice as choice


ENGINE, COMPILER = "a" * 40, "b" * 40


class ChoiceReceipt(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, GITHUB_RUN_ID="11", GITHUB_RUN_ATTEMPT="2")
        env.start()
        self.addCleanup(env.stop)
        self.record = dict(schema=1, profile="realistic_choice", engine=ENGINE, compiler=COMPILER,
                           run_id="11", attempt="2", binary_sha256="f" * 64, mixed=choice.summary())

    def render(self):
        return choice.render(self.record, ENGINE, COMPILER)

    def test_receipt_reconciles(self):
        m = self.record["mixed"]
        self.assertIn("6,241,213", self.render())
        self.assertEqual(m["dictionary_blocks"] + m["direct_blocks"] + m["front_blocks"], 2400)
        self.assertEqual(m["xor_blocks"] + m["density_blocks"] + m["raw_blocks"], 1600)
        self.assertEqual(m["selector_bytes"], 1600)
        self.assertEqual(m["float_header_bytes"], 1600 * 9)
        self.assertEqual(m["raw_float_bytes"], 1600 * 256 * 8)
        self.assertEqual(m["savings_bytes"], m["baseline_bytes"] - m["native_bytes"])
        self.assertEqual(m["savings_bytes"], m["density_float_bytes"] - m["chosen_float_bytes"]
                         - m["selector_bytes"] + m["sparse_bytes"] - m["string_bytes"])
        self.assertEqual(m["front_blocks"], 1)
        self.assertEqual(m["sparse_bytes"] - m["string_bytes"], 3)
        self.assertEqual(m["native_bytes"], 5834400)

    def test_float_raw_tie_and_density_win(self):
        bits = [0, (1 << 64) - 1]
        raw = struct.pack("<QQ", *bits)
        self.assertEqual(choice.float_body(bits, bytes(len(raw))), b"\x00" + raw)
        self.assertEqual(choice.float_body(bits, bytes(8)), b"\x02" + bytes(8))

    def test_rejects_altered_receipts(self):
        for key, wrong in (("engine", COMPILER), ("compiler", ENGINE), ("schema", True),
                           ("attempt", "1"), ("run_id", "12"), ("unexpected", True),
                           ("binary_sha256", "z" * 64), ("profile", "realistic_sparse")):
            with self.subTest(key=key), patch.dict(self.record, {key: wrong}), self.assertRaises(ValueError):
                self.render()
        for key in ("native_bytes", "savings_bytes", "baseline_sha256", "selector_bytes",
                    "native_sha256", "front_blocks", "density_blocks"):
            with self.subTest(key=key), patch.dict(self.record["mixed"], {key: 0}), self.assertRaises(ValueError):
                self.render()
        with patch.dict(self.record["mixed"], raw_blocks=False), self.assertRaises(ValueError):
            self.render()
        with self.assertRaises(ValueError):
            json.loads('{"mixed":{"a":1,"a":2}}', object_pairs_hook=choice.unique_object)

    def test_native_collection_compares_bytes_before_publication(self):
        wire = choice._oracle()[0]
        with patch.object(choice.subprocess, "check_output", return_value=wire):
            record = choice.collect(Path(__file__), ENGINE, COMPILER)
        self.assertEqual(record["mixed"]["native_sha256"], sha256(wire).hexdigest())
        self.assertEqual(choice.render(record, ENGINE, COMPILER), self.render())
        for invalid in (wire[:-1], wire + b"x", wire[:-1] + bytes([wire[-1] ^ 1])):
            with patch.object(choice.subprocess, "check_output", return_value=invalid), self.assertRaises(ValueError):
                choice.collect(Path(__file__), ENGINE, COMPILER)


if __name__ == "__main__":
    unittest.main()
