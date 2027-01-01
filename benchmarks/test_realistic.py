# SPDX-License-Identifier: Apache-2.0
"""Check receipt replay, block mismatch handling and trial accounting."""

import copy
import os
import unittest
from unittest.mock import patch

import realistic


class Receipt(unittest.TestCase):
    def setUp(self):
        mixed = realistic.model.summary()
        access = realistic.skew.expected()
        self.record = dict(profile="realistic", schema=1, engine="a" * 40, compiler="b" * 40,
                           run_id=os.getenv("GITHUB_RUN_ID"), attempt=os.getenv("GITHUB_RUN_ATTEMPT"),
                           dirty={"engine": False, "compiler": False},
                           heap_limit_bytes=1048576, binaries={"realistic": "c" * 64, "key_index": "d" * 64},
                           mixed=copy.deepcopy(mixed), access=copy.deepcopy(access),
                           generation_roundtrip_output_ns=[10] * 4,
                           trials=[dict(name=name, trial=i, build_ns=5, lookup_ns=10)
                                   for i in range(4) for name in
                                   (("uniform", "skewed") if i % 2 else ("skewed", "uniform"))])

    def test_summary_binds_data_identity_and_timings(self):
        render = lambda: realistic.render(self.record, "a" * 40, "b" * 40)
        text = render()
        self.assertIn("Modeled total with metadata", text)
        self.assertIn("skewed", text)
        for obj, key, wrong in [
                (self.record, "engine", "0" * 40),
                (self.record["mixed"], "density_bytes", 0),
                (self.record["access"]["scenarios"][0], "fifo_hits", 1_000_000),
                (self.record["trials"][0], "build_ns", -1),
                (self.record["trials"][0], "name", "uniform"),
                (self.record, "trials", self.record["trials"][:-1]),
                (self.record, "generation_roundtrip_output_ns", [True] * 4)]:
            with self.subTest(key=key), patch.dict(obj, {key: wrong}), self.assertRaises(ValueError):
                render()

    def test_block_comparison_rejects_mismatch_and_extra_bytes(self):
        with patch.object(realistic.model, "blocks", return_value=[b"abc", b"d"]):
            for bad in (b"axcd", b"abc", b"abcd!"):
                with self.assertRaises(ValueError):
                    realistic.verify_stream(bad)
