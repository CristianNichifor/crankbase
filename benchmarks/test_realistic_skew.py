# SPDX-License-Identifier: Apache-2.0
"""Tests for the deterministic realistic key-index access profile."""

import unittest

import realistic_skew


class RealisticSkewTests(unittest.TestCase):
    def test_exact_strata_are_independently_shuffled_and_repeatable(self):
        first = realistic_skew._profiles()
        second = realistic_skew._profiles()
        self.assertEqual(first, second)
        updates, lookups, hot_updates, cold_updates = first["skewed"]
        self.assertEqual((len(updates), len(lookups)), (2000, 2000))
        self.assertEqual((hot_updates, cold_updates), (1600, 400))
        self.assertEqual(sum(key >= 900 for key in updates), 1600)
        self.assertEqual(sum(key < 900 for key in updates), 400)
        self.assertEqual(sum(key >= 900 for key in lookups), 1600)
        self.assertEqual(sum(key < 900 for key in lookups), 400)
        self.assertNotEqual(updates, sorted(updates))
        self.assertNotEqual(lookups, sorted(lookups))
        self.assertNotEqual(updates, lookups)

    def test_uniform_control_covers_every_key_twice(self):
        updates, lookups, _, _ = realistic_skew._profiles()["uniform"]
        self.assertEqual(len(updates), 2000)
        self.assertEqual(len(lookups), 2000)
        self.assertEqual({key: updates.count(key) for key in range(1000)}, {key: 2 for key in range(1000)})
        self.assertEqual({key: lookups.count(key) for key in range(1000)}, {key: 2 for key in range(1000)})

    def test_expected_report_is_deterministic_and_has_replay_counters(self):
        report = realistic_skew.expected()
        self.assertEqual(report, realistic_skew.expected())
        self.assertEqual(report["updates"], 2000)
        self.assertEqual(report["lookups"], 2000)
        skewed, uniform = report["scenarios"]
        self.assertEqual((skewed["hot_updates"], skewed["cold_updates"]), (1600, 400))
        self.assertEqual((skewed["hot_lookups"], skewed["cold_lookups"]), (1600, 400))
        self.assertEqual((uniform["hot_updates"] + uniform["cold_updates"]), 2000)
        self.assertEqual((uniform["hot_lookups"] + uniform["cold_lookups"]), 2000)
        for scenario in report["scenarios"]:
            self.assertEqual(scenario["lookup_found"], 2000)
            self.assertEqual(scenario["indexed_keys"], 1000)
            self.assertTrue(0 <= scenario["fifo_hits"] <= scenario["lookup_found"])
            for digest in ("rows_sha256", "index_sha256", "query_sha256", "result_sha256"):
                self.assertRegex(scenario[digest], r"^[0-9a-f]{64}$")


@unittest.skipUnless(__name__ == "__main__", "requires the native key_index CLI")
class WarmProtocolTests(unittest.TestCase):
    def test_warm_readiness_keeps_q_answers_and_fifo_checks(self):
        from tempfile import TemporaryDirectory
        import subprocess
        from test_key_index import expected_index, row_bytes

        keys = [*range(100), 5, 6, 5]
        data = row_bytes(keys)
        index, state = expected_index(data)
        requests = [5, 6, 5, 7, 5, (1 << 64) - 1] + [42] * 2000
        request = b"Q" + b"".join(realistic_skew.struct.pack("<Q", key) for key in requests)
        with TemporaryDirectory(prefix="cb-warm-protocol-") as directory:
            root = realistic_skew.Path(directory)
            (root / "ROWS").write_bytes(data)
            build = subprocess.run([str(binary)], cwd=root, input=b"B", capture_output=True, timeout=60)
            self.assertEqual((build.returncode, build.stdout), (0, b""), build.stderr[:240])
            self.assertEqual((root / "PRIMARY").read_bytes(), index)
            cold = subprocess.run([str(binary)], cwd=root, input=request, capture_output=True, timeout=60)
            self.assertEqual(cold.returncode, 0, cold.stderr[:240])
            warm, _, _, _ = realistic_skew._warm_query(binary, root, request, cold.stdout)
            self.assertEqual(warm, cold.stdout)
            self.assertEqual(realistic_skew._verify_hits(warm, requests, state), 2001)


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    binary = parser.parse_args().binary.resolve()
    from unit_report import native_main
    native_main(argv=[__file__, "WarmProtocolTests"])
