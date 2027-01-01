# SPDX-License-Identifier: Apache-2.0
"""Keep measured targets separate from correctness and reproduce the block stream."""

from copy import deepcopy
import os
import unittest
from unittest.mock import patch

import business_oracle as oracle
import realistic_business as business


class BusinessReceipt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = oracle.summary()

    def setUp(self):
        env = patch.dict(os.environ, GITHUB_RUN_ID="11", GITHUB_RUN_ATTEMPT="3")
        env.start()
        self.addCleanup(env.stop)
        trials = [dict(blocks=6000, query_sha256=self.data["query_sha256"], order=order,
                       peak_rss_kib=2560 + i, plain_ns=100 + i, decoded_ns=200 + i)
                  for i, order in enumerate(business.ORDERS)]
        self.record = dict(schema=1, profile="realistic-business", engine="a"*40, compiler="b"*40,
                           run_id="11", attempt="3", binary_sha256="d"*64, heap_limit_bytes=1048576,
                           trials=trials, data=deepcopy(self.data), metrics=business.metrics(self.data, trials))

    def render(self):
        return business.render(self.record, "a"*40, "b"*40)

    def test_digest_and_accounting(self):
        self.assertIn("2,227,386", self.render())
        self.assertEqual(self.data["query_sha256"],
                         "40606c2abe21f108d8049e08402c2f7b4b3d8241bf302caf464f3081f2920a46")
        for group in ("families", "codecs"):
            for key in ("blocks", "raw_bytes", "encoded_bytes", "savings_bytes"):
                self.assertEqual(sum(row[key] for row in self.data[group].values()), self.data[key])
        self.assertFalse(self.record["metrics"]["meets_scan_parity"])
        self.assertFalse(self.record["metrics"]["meets_peak_2_5_mib"])
        self.assertTrue(self.record["metrics"]["meets_ratio_5x"])

    def test_reject_modified_receipts(self):
        for entry, field, value in ((self.record, "heap_limit_bytes", 0), (self.record, "attempt", "4"),
                                    (self.record["metrics"], "meets_scan_parity", True),
                                    (self.record["trials"][0], "order", 2),
                                    (self.record["trials"][1], "decoded_ns", 0),
                                    (self.record["trials"][3], "query_sha256", "0"*64),
                                    (self.record["data"]["codecs"]["xor"], "encoded_bytes", 0)):
            with self.subTest(field=field), patch.dict(entry, {field: value}), self.assertRaises(ValueError):
                self.render()

    def test_wire_and_digest_disagreement(self):
        expected, _ = oracle._oracle()
        raw = b"".join(oracle.FRAME.pack(len(body), digest, digest, 0, 0) + body
                       for body, digest in expected)
        self.assertEqual(oracle.verify_stream(raw, timed=False)["blocks"], 6000)
        for pos in (0, 8, 16, 24, 40, len(raw)-1):
            changed = bytearray(raw)
            changed[pos] ^= 1
            with self.assertRaises(ValueError):
                oracle.verify_stream(changed, timed=False)
        with self.assertRaises(ValueError):
            oracle.verify_stream(raw)
        with self.assertRaises(ValueError):
            oracle.verify_stream(raw + b"\0", timed=False)
