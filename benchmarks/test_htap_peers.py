# SPDX-License-Identifier: Apache-2.0
"""Exercise peer SQL and transport checks without installing either server."""

import sqlite3
import unittest
from unittest.mock import Mock, call

from htap_peers import ClickHouse, Postgres, schema


class PeerTests(unittest.TestCase):
    def test_postgres_conditional_update(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        db = Postgres(conn)
        db.query(schema("postgres"))
        db.query("INSERT INTO data (c0,c1,c2) VALUES (10,1,7),(11,1,7),(12,1,8)")
        self.assertEqual(db.read(10), (1, 7))
        self.assertEqual(db.query("SELECT c1499 FROM data WHERE c0=10"), [(0,)])
        db.update(10, 1, 8)
        self.assertEqual(db.read(10), (2, 8))
        with self.assertRaises(ValueError):
            db.update(10, 1, 8)
        self.assertEqual(sorted(db.groups()), [(7, 1), (8, 3)])
        with self.assertRaises(ValueError):
            db.read(13)

    def test_clickhouse_mutation(self):
        self.assertEqual(schema("clickhouse").count("UInt64"), 1500)
        db = ClickHouse(Mock())
        db.query = Mock(side_effect=[[(1,)], [], [(2, 8)]])
        db.update(10, 1, 8)
        self.assertEqual(db.query.call_args_list, [
            call("SELECT c1 FROM data WHERE c0=10"),
            call("ALTER TABLE data UPDATE c1=c1+1,c2=8 WHERE c0=10 AND c1=1 SETTINGS mutations_sync=1"),
            call("SELECT c1,c2 FROM data WHERE c0=10")])

    def test_clickhouse_rejects_stale_or_invisible_mutation(self):
        for results in ([[(2,)]], [[(1,)], [], [(1, 7)]], [[(1,)], [], [(2, 7)]]):
            db = ClickHouse(Mock())
            db.query = Mock(side_effect=results)
            with self.assertRaises(ValueError):
                db.update(10, 1, 8)

    def test_clickhouse_http(self):
        conn = Mock()
        response = conn.getresponse.return_value
        response.status = 200
        response.read.side_effect = [b"7\t1\n8\t3\n", b"2\n2\n", b"exception"]
        db = ClickHouse(conn)
        self.assertEqual(db.groups(), [(7, 1), (8, 3)])
        with self.assertRaises(ValueError):
            db.read(10)
        response.status = 500
        with self.assertRaises(RuntimeError):
            db.groups()




class Comparison(unittest.TestCase):
    def test_receipt_identity_and_overlap(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import htap_report as report

        stage = {"count": 1, "scheduled_to_reply": dict.fromkeys(
            ("p50_ns", "p95_ns", "p99_ns", "max_ns"), 1), "send_to_reply": {"p99_ns": 1}}
        result = dict.fromkeys(("write", "verify_write", "verify_read", "analytical"), stage)
        result.update(verified=1, overlapping_analytical=1, triple_overlap_ns=1)
        args = ("a"*40, "b"*40, "1", "2")
        from unittest.mock import patch
        with TemporaryDirectory() as path, patch.object(report.htap, "replay", return_value=result):
            root = Path(path)
            for engine in report.ENGINES:
                record = dict(engine=engine, revision=args[0], compiler_sha=args[1],
                              run_id="1", run_attempt="2", workload={}, profile="hosted")
                (root / f"{engine}.json").write_text(json.dumps(record))
            self.assertIn("Dispatch p99", report.report(root, *args))
            with self.assertRaises(ValueError):
                report.report(root, *args[:-1], "3")
            result["triple_overlap_ns"] = 0
            with self.assertRaises(ValueError):
                report.report(root, *args)


if __name__ == "__main__":
    unittest.main()
