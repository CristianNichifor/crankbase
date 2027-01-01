# SPDX-License-Identifier: Apache-2.0
"""Check current pgwire visibility at journal sync, saturation and export."""

import argparse
import os
from pathlib import Path
import select
import signal
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


@unittest.skipUnless(__name__ == "__main__", "requires pg_current and a native journal gate")
class PgPublication(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-pg-publish-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "store").mkdir()

    def test_completion_and_visibility_wait_for_sync(self):
        children = []
        with patch.dict(os.environ, CB_GENERATION_FAULT="SP"), serve(
                compiler, out / "pg_current/gate", self.root, on_start=children.append
        ) as (writer, _), connect(writer) as reader:
            startup(writer)
            startup(reader)
            writer.sendall(packet(b"Q", b"INSERT INTO data (c0,c1,c2) VALUES (0,1,55)\0"))
            child = children[0]
            try:
                wait_stopped(child)
                reader.sendall(packet(b"Q", b"SELECT SUM(c2) FROM data\0"))
                self.assertFalse(select.select([writer, reader], [], [], 0.1)[0])
            finally:
                if child.poll() is None:
                    child.send_signal(signal.SIGCONT)
            self.assertEqual(receive(writer), (b"C", b"INSERT 0 1\0"))
            self.assertEqual(receive(writer), (b"Z", b"I"))
            self.assertEqual(receive(reader)[0], b"T")
            self.assertEqual(receive(reader), (b"D", b"\0\1\0\0\0\x0255"))
            self.assertEqual(receive(reader), (b"C", b"SELECT 1\0"))
            self.assertEqual(receive(reader), (b"Z", b"I"))

    def test_failed_journal_sync_never_sends_completion(self):
        children = []
        trace = self.root / "fault"
        with self.assertRaisesRegex(RuntimeError, "^server exited with 3$"):
            with patch.dict(os.environ, CB_GENERATION_FAULT="SE"), trace.open("wb") as sink, serve(
                    compiler, out / "pg_current/gate", self.root, on_start=children.append, stderr=sink
            ) as (writer, _):
                startup(writer)
                writer.sendall(packet(b"Q", b"INSERT INTO data (c0,c1,c2) VALUES (0,1,55)\0"))
                first = writer.recv(1)
                children[0].wait(timeout=10)
        self.assertEqual(trace.read_bytes(), b"SE")
        self.assertEqual(first, b"")
        # A failed sync has uncertain persistence. Retrying the identical
        # version must converge whether or not its complete frame survived.
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            one(peer, "INSERT INTO data (c0,c1,c2) VALUES (0,1,55)", "", None, "INSERT 0 1")
            one(peer, "SELECT SUM(c2) FROM data", "sum", ["55"], "SELECT 1")

    def test_capacity_never_reports_a_successful_mutation(self):
        limit = SPAN * SLOTS
        with serve(compiler, server, self.root) as (writer, _):
            startup(writer)
            one(writer, "INSERT INTO data (c0,c1,c2) VALUES (0,1,1)", "", None, "INSERT 0 1")
            for version in range(1, limit):
                one(writer, f"UPDATE data SET c2={version + 1} WHERE c0=0 AND c1={version}",
                    "", None, "UPDATE 1")
            pending = f"UPDATE data SET c2=999 WHERE c0=0 AND c1={limit}"
            rejected = query(writer, pending)
            self.assertEqual([tag for tag, _ in rejected], [b"E", b"Z"])
            self.assertEqual(decode_error(rejected[0][1])["C"], "53300")
            one(writer, "SELECT c2 FROM data", "c2", [str(limit)], "SELECT 1")
            self.assertEqual(subprocess.check_output([out / "export_generation/program"],
                                                     cwd=self.root, timeout=30), b"1\n")
            one(writer, pending, "", None, "UPDATE 1")
        with serve(compiler, server, self.root) as (reader, _):
            startup(reader)
            one(reader, "SELECT c2 FROM data", "c2", ["999"], "SELECT 1")

    def test_psql_and_psycopg_share_current_grouped_snapshot(self):
        import psycopg
        with serve(compiler, server, self.root) as (peer, _):
            port = peer.getpeername()[1]
            dsn = (f"host=127.0.0.1 port={port} user=crankbase dbname=crankbase "
                   "sslmode=disable gssencmode=disable connect_timeout=5")
            command = ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-d", dsn]
            with psycopg.connect(dsn, autocommit=True, prepare_threshold=None) as conn:
                conn.execute("INSERT INTO data (c0,c1,c2) VALUES (0,1,7)")
                conn.execute("INSERT INTO data (c0,c1,c2) VALUES (1,1,7)")
                sql = "SELECT c2, SUM(c1) FROM data GROUP BY c2"
                result = subprocess.check_output(command + ["-c", sql, "-c",
                    "UPDATE data SET c2=8 WHERE c0=1 AND c1=1"], timeout=15)
                self.assertEqual(result, b"7|2\n")
                self.assertEqual(conn.execute(sql).fetchall(), [(7, 1), (8, 2)])
                self.assertEqual(conn.execute("SELECT c2, COUNT(*) FROM data GROUP BY c2").fetchall(),
                                 [(7, 1), (8, 1)])
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    conn.execute("SELECT c3, SUM(c2) FROM data GROUP BY c3")
                self.assertEqual(conn.execute("SELECT SUM(c2) FROM data").fetchone(), (15,))


if __name__ == "__main__":
    from resident import serve
    from test_generations import SPAN, SLOTS, wait_stopped
    from test_pg_current import startup, one, query, receive, packet, decode_error
    from test_updates import connect
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = args.compiler.resolve(), args.generations.resolve()
    server = out / "pg_current/program"
    native_main(argv=[__file__])
