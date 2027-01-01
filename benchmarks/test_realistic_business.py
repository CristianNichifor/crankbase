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

    @staticmethod
    def diagnostic_wire(fixture, order):
        expected, _, scans, _ = oracle._fixture(fixture)
        sample = (2, 3, 100) if order else (0, 0, 0)
        wire = bytearray()
        for i, ((body, _), (_, result)) in enumerate(zip(expected, scans, strict=True)):
            first = (i // 1500 + i % 1500 + order // 2) % 2
            wire.extend(oracle.DIAGNOSTIC.pack(len(body), first, 5 if order else 0,
                                               *result, *sample, *result, *sample))
            wire.extend(body)
        return wire

    def test_diagnostic_wire(self):
        for fixture, matches, digest in (
                ("business", 566068, "65e005de96b461bc1451aa680119b03566369909b2d73dd48f639be9ada80d56"),
                ("noisy", 486338, "ca630080c7942a950ac95e05ef27bc66d0c5e7385a0af3cb8d9231e5e69705b8")):
            wire = self.diagnostic_wire(fixture, 0)
            trial = oracle.verify_diagnostic(wire, fixture, 0)
            self.assertEqual(trial["query_sha256"], digest)
            self.assertEqual(oracle.diagnostic_summary(fixture)["matches"], matches)
            for pos in (0, 8, 16, 24, 56, 64, 72, 80, 104, 136, 144, 152, 160, 184, len(wire) - 1):
                wire[pos] ^= 1
                with self.subTest(fixture=fixture, pos=pos), self.assertRaises(ValueError):
                    oracle.verify_diagnostic(wire, fixture, 0)
                wire[pos] ^= 1
            for bad in (wire[:183], wire[:-1], wire + b"x"):
                with self.assertRaises(ValueError):
                    oracle.verify_diagnostic(bad, fixture, 0)
            for order in (1, 2):
                with self.assertRaises(ValueError):
                    oracle.verify_diagnostic(wire, fixture, order)

    def test_diagnostic_collect_and_replay(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with self.assertRaises(ValueError):
            business.render(self.record, "a"*40, "b"*40, require_diagnostics=True)
        modes = []

        def run(command, input, timeout):
            Path(command[-2]).write_text("2561")
            mode, = input
            modes.append(mode)
            if mode < 3:
                return b"".join(oracle.FRAME.pack(len(body), digest, digest, 1, 2) + body
                                for body, digest in oracle._oracle()[0])
            return self.diagnostic_wire("business" if mode < 6 else "noisy", mode % 3)

        with TemporaryDirectory() as work, patch.object(business.subprocess, "check_output", run):
            program = Path(work) / "program"
            program.write_bytes(b"test")
            program.with_name("module.c").write_text("#define UNI_MEMORY_LIMIT 1048576ULL\n")
            self.record = business.collect(program, "a"*40, "b"*40)
        self.assertEqual(modes, [1, 2, 2, 1, 4, 5, 5, 4, 7, 8, 8, 7])
        self.assertIn("Paired query diagnostics", self.render())
        diagnostics = self.record["diagnostics"]
        for fixture in ("business", "noisy"):
            m = diagnostics[fixture]["metrics"]
            self.assertFalse(m["meets_peak_2_5_mib"])
            for name, count in m["data"]["codecs"].items():
                row = m["median_ns"][name]
                self.assertEqual(row["plain_query_ns"], count * 5)
                self.assertEqual(row["decoded_query_ns"], count * 10)
                self.assertEqual(row["decoded_over_plain_speed"], 0.5)
                self.assertFalse(row["meets_query_parity"])
        item = diagnostics["business"]
        trial = item["trials"][0]
        for entry, field, value in ((diagnostics, "noisy", item),
                                    (item["metrics"]["median_ns"]["all"], "decode_ns", 1),
                                    (item["metrics"]["data"], "matches", 0),
                                    (trial, "order", 2), (trial, "query_sha256", "0"*64),
                                    (trial, "peak_rss_kib", True), (trial, "samples", [])):
            with self.subTest(field=field), patch.dict(entry, {field: value}), self.assertRaises(ValueError):
                self.render()
        for value in (True, -1, 2**64, 1.1, 6):
            trial["samples"][0][0] = value
            with self.assertRaises(ValueError):
                self.render()
