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
        self.record = dict(profile="realistic", schema=3, engine="a" * 40, compiler="b" * 40,
                           run_id=os.getenv("GITHUB_RUN_ID"), attempt=os.getenv("GITHUB_RUN_ATTEMPT"),
                           dirty={"engine": False, "compiler": False},
                           heap_limit_bytes=1048576, binaries={"realistic_compact": "f" * 64, "realistic_packed": "e" * 64, "realistic": "c" * 64, "key_index": "d" * 64},
                           mixed=copy.deepcopy(mixed), access=copy.deepcopy(access),
                           compact_roundtrip_output_ns=[10] * 6,
                           stream_peak_rss_kib=dict(realistic=123, realistic_packed=234, realistic_compact=345),
                           packed_roundtrip_output_ns=[10] * 6, generation_roundtrip_output_ns=[10] * 6,
                           trials=[dict(name=name, trial=i, build_ns=5, lookup_ns=10, open_ns=3, warm_lookup_ns=6, exit_ns=1)
                                   for i in range(4) for name in
                                   (("uniform", "skewed") if i % 2 else ("skewed", "uniform"))])

    def test_summary_binds_data_identity_and_timings(self):
        render = lambda: realistic.render(self.record, "a" * 40, "b" * 40)
        text = render()
        self.assertIn("Packed stream including metadata", text)
        self.assertIn("skewed", text)
        for obj, key, wrong in [
                (self.record["mixed"], "compact_bytes", 1),
                (self.record["stream_peak_rss_kib"], "realistic", 0),
                (self.record, "compact_roundtrip_output_ns", [False] * 4),
                (self.record["mixed"], "packed_sha256", "0" * 64),
                (self.record["trials"][0], "warm_lookup_ns", 8),
                (self.record, "packed_roundtrip_output_ns", [0] * 4),
                (self.record, "engine", "0" * 40),
                (self.record["mixed"], "density_bytes", 0),
                (self.record["access"]["scenarios"][0], "fifo_hits", 1_000_000),
                (self.record["trials"][0], "build_ns", -1),
                (self.record["trials"][0], "name", "uniform"),
                (self.record, "trials", self.record["trials"][:-1]),
                (self.record, "generation_roundtrip_output_ns", [True] * 4)]:
            with self.subTest(key=key), patch.dict(obj, {key: wrong}), self.assertRaises(ValueError):
                render()

    def test_original_stream_replay(self):
        record = self.record
        record["schema"] = 2
        for k in ("packed_roundtrip_output_ns", "generation_roundtrip_output_ns"):
            record[k] = record[k][:4]
        del record["binaries"]["realistic_compact"], record["compact_roundtrip_output_ns"], record["stream_peak_rss_kib"]
        record["mixed"] = {k: v for k, v in record["mixed"].items() if not k.startswith("compact_")}
        self.assertIn("7,718,204", realistic.render(record, "a" * 40, "b" * 40))
        record["schema"] = 1
        record["mixed"] = realistic.baseline(record["mixed"])
        del record["binaries"]["realistic_packed"], record["packed_roundtrip_output_ns"]
        for trial in record["trials"]:
            for key in ("open_ns", "warm_lookup_ns", "exit_ns"):
                del trial[key]
        self.assertIn("15,181,236", realistic.render(record, "a" * 40, "b" * 40))

    def test_block_comparison_rejects_mismatch_and_extra_bytes(self):
        with patch.object(realistic.model, "blocks", return_value=[b"abc", b"d"]):
            for bad in (b"axcd", b"abc", b"abcd!"):
                with self.assertRaises(ValueError):
                    realistic.verify_stream(bad)
