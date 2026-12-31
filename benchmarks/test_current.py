# SPDX-License-Identifier: Apache-2.0
"""Exercise current CI proof requirements against altered copies of published receipts."""

from pathlib import Path
import unittest

if __package__:
    from . import summary
else:
    import summary

ARCHIVE = Path(__file__).resolve().parents[1] / "docs/evidence/scorecard-ebc1010"


class CurrentTests(unittest.TestCase):
    def setUp(self):
        self.data = summary.load_json(ARCHIVE / "evidence.json")
        self.engine = self.data["builds"]["engine"]["commit"]
        self.compiler = self.data["compiler"]["commit"]
        self.peers = self.data["peers"]["source"]["commit"]

    def validate(self):
        summary.validate_current(self.data, self.engine, self.compiler, self.peers)

    def test_with_and_without_peer_checkout(self):
        self.validate()
        peers = self.peers
        self.peers = None
        with self.assertRaises(ValueError):
            self.validate()
        del self.data["peers"]
        self.validate()
        self.peers = peers
        with self.assertRaises(ValueError):
            self.validate()

    def test_checkout_and_build_metadata(self):
        d = self.data
        peer = d["peers"]
        engine = d["builds"]["engine"]
        for target, key, value in (
            (d, "invalid_cases", 0), (engine, "dirty", True),
            (d["timing"]["compiler"], "dirty", True), (peer["source"], "commit", "0" * 40),
            (engine, "sha256", ""), (d["heap_control"], "sha256", engine["sha256"]),
            (d["timing"], "binary_sha256", "z" * 64), (d["timing"], "build_ns", True),
            (peer["builds"]["rust"], "flags", ["-C", "overflow-checks=no"]),
            (peer["builds"]["c"], "source_sha256", None), (peer, "builds", {}),
            (peer, "rounds", peer["rounds"][:3]),
        ):
            with self.subTest(key=key):
                previous, target[key] = target[key], value
                with self.assertRaises(ValueError):
                    self.validate()
                target[key] = previous

    def test_consistent_but_wrong_revision(self):
        self.data["compiler"]["commit"] = self.data["timing"]["compiler"]["commit"] = "0" * 40
        with self.assertRaises(ValueError):
            self.validate()

    def test_matching_but_incomplete_snapshots(self):
        for key, value in (("generation", 3), ("manifest_sha256", ""), ("files", {}), ("snapshot_bytes", 0)):
            with self.subTest(key=key):
                mvp = summary.load_json(ARCHIVE / "mvp.json")
                for stage in ("append", "retry"):
                    mvp["snapshots"][stage][key] = value
                with self.assertRaises(ValueError):
                    summary.render_snapshot(mvp, self.data)

    def test_missing_retry_and_wrong_query_results(self):
        for stage in ("retry_append", "before_retry_65537_projection_1499", "excluded_projection_1"):
            with self.subTest(stage=stage):
                mvp = summary.load_json(ARCHIVE / "mvp.json")
                samples = mvp["samples"]
                sample = next(s for s in samples if s["stage"] == stage)
                if stage == "retry_append":
                    samples.remove(sample)
                else:
                    sample["stdout"] = "0\n"
                with self.assertRaises(ValueError):
                    summary.render_snapshot(mvp, self.data)
