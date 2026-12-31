# SPDX-License-Identifier: Apache-2.0
"""Focused checks for benchmark summary validation and Markdown output."""

import unittest

if __package__:
    from . import summary
else:
    import summary


class SummaryTests(unittest.TestCase):
    def evidence(self, peer_rounds=3):
        rows = 257
        logical_bytes = rows * summary.COLUMNS * 8
        verified = {str(count): summary.expected(count).decode().splitlines()
                    for count in summary.expected_case_rows(rows)}
        engine_metrics = self.metrics(logical_bytes, 100_000_000, 4352)
        rounds = []
        for round_index in range(peer_rounds):
            round_data = []
            for name, elapsed in (("engine", 100_000_000 + round_index * 10_000_000),
                                  ("c", 80_000_000 + round_index * 10_000_000),
                                  ("rust", 120_000_000 + round_index * 10_000_000)):
                round_data.append({"build": name, **self.metrics(logical_bytes, elapsed, 4096)})
            if round_index >= 3:
                round_data.reverse()
            start = round_index % 3
            rounds.append(round_data[start:] + round_data[:start])
        return {
            "profile": "smoke", "rows": rows, "logical_bytes": logical_bytes,
            "page_bytes": summary.PAGE_BYTES, "heap_limit_bytes": summary.PAGE_BYTES,
            "flags": ["--target", "native", "--release", "--memory-limit", str(summary.PAGE_BYTES)],
            "chunks": 1, "pages": 2, "engine_threads": 1,
            "heap_control": {"limit_bytes": summary.PAGE_BYTES - 1, "rows": 1, "exit": 1},
            "compiler": {"commit": "c" * 40, "dirty": False},
            "builds": {"engine": {"commit": "e" * 40, "dirty": False, **engine_metrics}},
            "verified": verified,
            "peers": {"scope": "same generated workload; heap limit applies only to engine",
                      "rounds": rounds},
        }

    @staticmethod
    def metrics(logical_bytes, elapsed_ns, rss_kib):
        return {
            "elapsed_ns": elapsed_ns,
            "elapsed_ms": elapsed_ns / 1_000_000,
            "effective_gb_s": logical_bytes / elapsed_ns,
            "effective_mb_s": logical_bytes * 1_000 / elapsed_ns,
            "peak_rss_kib": rss_kib,
            "rss_below_5_mib": rss_kib < 5 * 1024,
        }

    @staticmethod
    def latency():
        return {
            "engine": {"commit": "e" * 40}, "compiler": {"commit": "c" * 40},
            "scope": "Each fresh native process includes startup and exit.",
            "commits": 128,
            "durations_ns": {
                "write": [1_000_000] * 64 + [2_000_000] * 58 + [3_000_000] * 6,
                "fresh_read": [500_000] * 64 + [750_000] * 58 + [900_000] * 6,
                "exact_retry": [700_000] * 64 + [800_000] * 58 + [1_100_000] * 6,
            },
            "nearest_rank_percentiles_ns": {
                "write": {"p50": 1_000_000, "p95": 2_000_000, "p99": 3_000_000},
                "fresh_read": {"p50": 500_000, "p95": 750_000, "p99": 900_000},
                "exact_retry": {"p50": 700_000, "p95": 800_000, "p99": 1_100_000},
            },
        }

    def test_markdown_has_profile_scope_and_latency(self):
        markdown = summary.render(self.evidence(), self.latency())
        self.assertIn("Column benchmark · smoke", markdown)
        self.assertIn("257 rows × 1,500 columns", markdown)
        self.assertIn("Peer medians (3 rounds)", markdown)
        self.assertIn("Row store latency", markdown)
        self.assertIn("p50 (ms)", markdown)
        self.assertIn("fresh native process", markdown)

    def test_six_peer_rounds_supported_and_medians_are_independent(self):
        evidence = self.evidence(peer_rounds=6)
        validated = summary.validate_evidence(evidence)
        self.assertEqual(validated["peer_rounds"], 6)
        rates = [item["effective_gb_s"] for row in evidence["peers"]["rounds"]
                 for item in row if item["build"] == "engine"]
        elapsed = [item["elapsed_ms"] for row in evidence["peers"]["rounds"]
                   for item in row if item["build"] == "engine"]
        self.assertEqual(validated["peers"]["engine"][0], summary.statistics.median(elapsed))
        self.assertEqual(validated["peers"]["engine"][1], summary.statistics.median(rates))
        self.assertIn("Peer medians (6 rounds)", summary.render(evidence))

    def test_mixed_revisions_and_incorrect_percentiles_fail(self):
        latency = self.latency()
        latency["compiler"]["commit"] = "0" * 40
        with self.assertRaisesRegex(ValueError, "revisions differ"):
            summary.render(self.evidence(), latency)
        latency = self.latency()
        latency["nearest_rank_percentiles_ns"]["write"]["p95"] += 1
        with self.assertRaisesRegex(ValueError, "raw durations"):
            summary.validate_latency(latency)

    def test_duplicate_order_fails(self):
        evidence = self.evidence()
        rounds = evidence["peers"]["rounds"]
        rounds[1] = rounds[0]
        with self.assertRaisesRegex(ValueError, "duplicate peer order"):
            summary.validate_evidence(evidence)

    def test_archived_scale_receipts(self):
        from pathlib import Path
        directory = Path(__file__).resolve().parents[1] / "docs" / "evidence"
        for profile in ("full", "scale-sim"):
            data = summary.load_json(directory / f"{profile}-2be70c0.json")
            self.assertEqual(summary.validate_evidence(data)["profile"], profile)

    def test_oracle_mismatch_fails(self):
        evidence = self.evidence()
        evidence["verified"]["257"][5] = "0"
        with self.assertRaisesRegex(ValueError, "independent oracle"):
            summary.validate_evidence(evidence)

    def test_elapsed_throughput_mismatch_fails(self):
        evidence = self.evidence()
        evidence["builds"]["engine"]["effective_gb_s"] *= 2
        with self.assertRaisesRegex(ValueError, "effective_gb_s"):
            summary.validate_evidence(evidence)

    def test_page_heap_and_tier_mismatch_fail(self):
        for field, value in (("heap_limit_bytes", summary.PAGE_BYTES - 1),
                             ("chunks", 2), ("pages", 3)):
            with self.subTest(field=field):
                evidence = self.evidence()
                evidence[field] = value
                with self.assertRaises(ValueError):
                    summary.validate_evidence(evidence)

    def test_below_limit_control_must_fail(self):
        evidence = self.evidence()
        evidence["heap_control"]["exit"] = 0
        with self.assertRaisesRegex(ValueError, "exit 1"):
            summary.validate_evidence(evidence)

    def test_peer_round_count_and_latency_order_are_validated(self):
        evidence = self.evidence()
        evidence["peers"]["rounds"].pop()
        with self.assertRaisesRegex(ValueError, "three or six"):
            summary.validate_evidence(evidence)
        latency = self.latency()
        latency["nearest_rank_percentiles_ns"]["write"]["p50"] = 4_000_000
        with self.assertRaisesRegex(ValueError, "not ordered"):
            summary.validate_latency(latency)


if __name__ == "__main__":
    unittest.main()
