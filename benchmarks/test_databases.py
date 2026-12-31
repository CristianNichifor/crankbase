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
