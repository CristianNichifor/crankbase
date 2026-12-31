# SPDX-License-Identifier: Apache-2.0
"""Check the workflow summary against archived and synthetic measurement bundles."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import ingest
import summary
import widths

ARCHIVE = Path(__file__).resolve().parents[1] / "docs/evidence"
SCORECARD = ARCHIVE / "scorecard-ebc1010"


def sample(stage, output):
    return {"stage": stage, "stdout": output, "elapsed_ns": 10_000_000, "peak_rss_kib": 4096}


def ingest_fixture(scan):
    hashes = {name: "a" * 64 for name in
              ("MANIFEST", "s0000000000000001", "s0000000000000002", "c0000000000000001", "c0000000000000002")}
    runs = []
    for mode in ingest.ORDER:
        samples = [sample("load-1", "1\n"), sample("load-2", "2\n")]
        if mode == "standalone":
            samples.append(sample("index", "2\n"))
        prepare = sum(s["elapsed_ns"] for s in samples)
        samples.append(sample("selective", ingest.projected(scan["rows"], ingest.COLUMNS - 1).decode()))
        samples.append(sample("reader", ingest.expected(scan["rows"]).decode()))
        runs.append({"mode": mode, "samples": samples, "prepare_ns": prepare, "sha256": hashes})
    return {"profile": "chunk", "engine": scan["builds"]["engine"], "compiler": scan["compiler"],
            "columns": ingest.COLUMNS, "runs": runs, "binary_sha256": {"nibble": "b" * 64}}


def width_fixture(scan):
    cases = []
    for width in widths.WIDTHS:
        answer = widths.expected([widths.records(width)], width - 1).decode()
        samples = [sample("loader", "1\n"), sample("reader", answer), sample("selective", answer)]
        cases.append({"width": width, "files": widths.sizes(width), "samples": samples})
    return {"engine": scan["builds"]["engine"]["commit"], "compiler": scan["compiler"]["commit"],
            "cases": cases, "rows": widths.ROWS, "refused_width": widths.REFUSED}


def writer_fixture(scan):
    def row(size):
        return {"elapsed_ns": 10, "sha256": {"ROW.WAL": "a" * 64, "ROW.MANIFEST": "b" * 64},
                "sequences": [((i // size) + 1) * size for i in range(128)]}

    return {"engine": scan["builds"]["engine"], "compiler": scan["compiler"],
            "column": {"column": {"file_bytes_read": 3072688, "elapsed_ns": 100},
                       "loader": {"file_bytes_read": 30721408, "elapsed_ns": 200}},
            "row": {"session": row(1), "automatic": row(16)},
            "hybrid": [{"rows": n, "wal_bytes": n * 12000 + i * 20,
                        "manifest_bytes": 64, "elapsed_ns": 1}
                       for i, n in enumerate((1, 17, 255, 256), 1)]}


class OverviewTests(unittest.TestCase):
    def test_bounded_writer_validation(self):
        import writers
        data = writer_fixture(summary.load_json(SCORECARD / "evidence.json"))
        for target, key, invalid in ((data["row"]["automatic"]["sequences"], 0, 17),
                                     (data["column"]["column"], "file_bytes_read", 0),
                                     (data["hybrid"][2], "wal_bytes", 100),
                                     (data["row"]["session"], "elapsed_ns", 0)):
            previous = target[key]
            target[key] = invalid
            with self.assertRaises(ValueError):
                writers.render(data)
            target[key] = previous

    def test_scale_only_run(self):
        report = summary.render_directory(SCORECARD / "full", ci=True)
        overview, details = report.split("<details>", 1)
        self.assertIn("100,000,000 rows", overview)
        self.assertIn("| Scan only |", overview)
        self.assertIn("| Peak RSS |", overview)
        self.assertNotIn("Persisted scan", overview)
        self.assertIn("Where the time goes", details)

    def test_legacy_recovery_optional(self):
        report = summary.render_directory(SCORECARD)
        self.assertIn("Column recovery passed", report)
        self.assertIn("Row recovery passed", report)
        self.assertIn("Persisted scan", report)
        with self.assertRaisesRegex(ValueError, "missing row-store/session.json"):
            summary.render_directory(SCORECARD, ci=True)

    def test_chunk_without_recovery_and_mixed_revisions(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "row-store").mkdir()
            scan = summary.load_json(SCORECARD / "evidence.json")
            for name in ("evidence.json", "mvp.json", "appends.json"):
                (root / name).write_bytes((SCORECARD / name).read_bytes())
            # Reuse the paired Row timings as fixtures for this synthetic bundle.
            for name in ("session.json", "latency.json"):
                data = summary.load_json(ARCHIVE / "row-b64397b" / name)
                data["engine"]["commit"] = scan["builds"]["engine"]["commit"]
                data["compiler"]["commit"] = scan["compiler"]["commit"]
                (root / "row-store" / name).write_text(json.dumps(data))
            for name, fixture in (("ingest.json", ingest_fixture), ("widths.json", width_fixture),
                                  ("writers.json", writer_fixture)):
                with self.assertRaisesRegex(ValueError, f"missing {name}"):
                    summary.render_directory(root, ci=True)
                (root / name).write_text(json.dumps(fixture(scan)))

            report = summary.render_directory(root, ci=True)
            overview, details = report.split("<details>", 1)
            self.assertIn("| Index during load | 20.000 ms", overview)
            self.assertIn("| First indexed projection | 10.000 ms", overview)
            self.assertIn("| Index after load | 30.000 ms", overview)
            self.assertIn("| Automatic Row commits | 8 |", overview)
            self.assertIn("| Hybrid single row | 12,020 B |", overview)
            self.assertIn("| Column session reads | 3,072,688 B |", overview)
            self.assertIn("| Warm Row write | 0.326 ms", overview)
            self.assertIn("Indexed ingest by column count", details)
            self.assertIn("All five file hashes match", details)
            self.assertEqual(report.count("<details>"), report.count("</details>"))
            self.assertNotIn("recovery passed", report)

            for name in ("ingest.json", "widths.json"):
                path = root / name
                original = path.read_bytes()
                data = json.loads(original)
                if name == "ingest.json":
                    data["engine"]["commit"] = "0" * 40
                else:
                    data["compiler"] = "0" * 40
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, "revisions differ"):
                    summary.render_directory(root, ci=True)
                path.write_bytes(original)


if __name__ == "__main__":
    unittest.main()
