# SPDX-License-Identifier: Apache-2.0
"""Check SQL generation and the fields shared with the independent oracle."""

import sqlite3
import unittest

from databases import LAST, expected, projected, queries, sql_answer


class DatabaseTests(unittest.TestCase):
    def test_expression_and_oracle(self):
        # SQLite is a test-only evaluator for the portable SELECT expressions.
        db = sqlite3.connect(":memory:")
        try:
            if db.getlimit(sqlite3.SQLITE_LIMIT_COLUMN) < 1500:
                self.skipTest("local SQLite column limit is below 1500")
            for rows in (1, 257):
                query = queries("DuckDB", rows)
                create = query["create"].replace(f"range({rows}) t(i)", "source")
                db.execute("CREATE TABLE source(i integer)")
                db.executemany("INSERT INTO source VALUES (?)", ((i,) for i in range(rows)))
                db.execute(create)
                for op, output in [("checksum", expected(rows)), ("projection", projected(rows, LAST))]:
                    sql = query[op]
                    self.assertEqual(sql, queries("ClickHouse", rows)[op].replace("default.wide", "wide"))
                    self.assertEqual(db.execute(sql).fetchone(), tuple(map(int, sql_answer(output, op).split(b","))))
                db.execute("DROP TABLE source")
                db.execute("DROP TABLE wide")
        finally:
            db.close()

    def test_clickhouse_materializes_unsigned_columns(self):
        sql = queries("ClickHouse", 65_537)["create"]
        self.assertIn("numbers(65537)", sql)
        self.assertEqual(sql.count("toUInt64("), 1500)
        self.assertIn("AS c1499", sql)

    def test_published_results(self):
        import json
        from pathlib import Path
        from databases import ENGINES, render

        path = Path(__file__).resolve().parents[1] / "docs/evidence/databases-72d7497.json"
        data = json.loads(path.read_text())
        self.assertEqual(data["rows"], 65_537)
        for engine in ENGINES:
            if engine != "CrankBase":
                self.assertEqual(data["sql"][engine], queries(engine, data["rows"]))
            for stage, answer in (("checksum", expected(data["rows"])),
                                  ("projection", projected(data["rows"], LAST))):
                records = [s for s in data["samples"] if s["stage"] == stage and s["engine"] == engine]
                self.assertEqual([s["round"] for s in records], list(range(7)))
                result = answer if engine == "CrankBase" else sql_answer(answer, stage)
                for sample in records:
                    self.assertEqual(sample["stdout"].encode(), result)
        report = render(data)
        for value in ("521.218", "804.221", "2594.649", "464.068", "52.190", "508.372"):
            self.assertIn(value, report)

    def test_indexed_receipt(self):
        import json
        from pathlib import Path
        from databases import render

        path = Path(__file__).resolve().parents[1] / "docs/evidence/databases-ea0ac0a.json"
        data = json.loads(path.read_text())
        self.assertEqual(data["rows"], 65_537)
        report = render(data)
        for text in ("789,504,296 bytes", "1,065,104 bytes", "12,136 bytes", "CrankBase selective"):
            self.assertIn(text, report)
        # Revalidate the warm-up too, even though its duration is excluded.
        warmup = next(s for s in data["samples"] if s["stage"] == "projection" and not s["round"])
        for obj, key, value in ((warmup, "stdout", ""), (warmup, "round", 1),
                                (warmup, "elapsed_ns", 0), (warmup, "peak_rss_kib", -1),
                                (data["projection_io"], "index_ns", 1),
                                (data["projection_io"]["selective"], "bytes", 1)):
            with self.subTest(key=key):
                original = obj[key]
                obj[key] = value
                with self.assertRaises(ValueError):
                    render(data)
                obj[key] = original
