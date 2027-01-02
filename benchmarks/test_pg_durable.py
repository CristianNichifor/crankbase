# SPDX-License-Identifier: Apache-2.0
"""Verify the independently published SQL durability watermark."""

import argparse
import os
from pathlib import Path
import signal
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_pg_current import cycle, decode_error, one, query, rows, startup
from test_pg_live_reader import await_stop, send
from test_winner_runs import DELETED, NULL, Replay, WORD, ROW, fnv64


@unittest.skipUnless(__name__ == "__main__", "needs native durable SQL listeners and barrier gate")
class PgDurable(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-pg-durable-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.head = self.store / "LIVE.WAL"
        self.mark = self.store / "LIVE.DURABLE"
        self.replay = Replay()
        self.replay.add(1, 10)
        self.replay.add(2, state=NULL)
        (self.store / "WINNERS").write_bytes(self.replay.snapshot())
        subprocess.run([initializer], cwd=self.root, check=True, timeout=30)
        self.base, = WORD.unpack((self.store / "LIVE.BASE").read_bytes()[-8:])

    def expected(self):
        high = len(self.replay.events) // ROW.size
        live = sum(row[4] != DELETED for row in self.replay.latest.values())
        data = struct.pack("<6Q", 0x31444c43, self.base, high, live,
                           high - 2, fnv64(self.replay.events))
        return data + WORD.pack(fnv64(data))

    def error(self, peer, sql, code):
        messages = query(peer, sql)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"])
        self.assertEqual(decode_error(messages[0][1])["C"], code)

    def rejected(self, binary):
        with self.assertRaisesRegex(RuntimeError, "^server exited with 3$"):
            with serve(compiler, binary, self.root) as (peer, _):
                try:
                    startup(peer)
                except (EOFError, ConnectionResetError):
                    pass
                else:
                    self.fail("service opened with invalid durable history")

    def test_change_257_cannot_cross_the_wal_barrier(self):
        for i in range(1, 257):
            self.replay.add(1, i)
        body = struct.pack("<5Q", 0x31574c43, self.base, 258, 2, 256)
        body += self.replay.events[2 * ROW.size:]
        self.head.write_bytes(body + WORD.pack(fnv64(body)))
        self.rejected(reader)
        children = []
        with patch.dict(os.environ, CB_DURABLE_FAULT="P"), \
                serve(compiler, gate, self.root, on_start=children.append) as (primary, _):
            startup(primary)
            self.assertEqual(self.mark.read_bytes(), self.expected())
            with serve(compiler, reader, self.root) as (safe, _), \
                    serve(compiler, visible, self.root) as (early, _):
                startup(safe)
                startup(early)
                try:
                    send(primary, "UPDATE data SET c2=257 WHERE c0=1 AND c1=257")
                    await_stop(children[0])
                    self.assertTrue((self.store / "LIVE.S0").exists())
                    one(early, "SELECT SUM(c2) FROM data AT LEAST LSN 259", "sum", ["257"], "SELECT 1")
                    self.assertEqual(self.mark.read_bytes(), self.expected())
                    one(safe, "SELECT crank_lsn()", "crank_lsn", ["258"], "SELECT 1")
                    one(safe, "SELECT SUM(c2) FROM data", "sum", ["256"], "SELECT 1")
                    self.error(safe, "SELECT c2 FROM data WHERE c0=1 AT LEAST LSN 259", "40001")
                    self.error(safe, "SELECT SUM(c3) FROM data AT LEAST LSN 259", "42501")
                    with serve(compiler, reader, self.root) as (fresh, _):
                        startup(fresh)
                        one(fresh, "SELECT c2 FROM data WHERE c0=1", "c2", ["256"], "SELECT 1")
                finally:
                    children[0].send_signal(signal.SIGCONT)
                self.assertEqual(rows(cycle(primary)), ([], [], ["UPDATE 1"]))
                self.replay.add(1, 257)
                self.assertEqual(self.mark.read_bytes(), self.expected())
                one(safe, "SELECT SUM(c2) FROM data AT LEAST LSN 259", "sum", ["257"], "SELECT 1")

    def failed_write(self, statement, fault):
        children = []
        status = -9 if fault in ("K", "A") else 3
        with patch.dict(os.environ, CB_DURABLE_FAULT=fault):
            with self.assertRaisesRegex(RuntimeError, f"^server exited with {status}$"):
                with serve(compiler, gate, self.root, on_start=children.append) as (peer, _):
                    startup(peer)
                    with self.assertRaises(EOFError):
                        query(peer, statement)
                    self.assertEqual(children[0].wait(timeout=10), status)
            if status == -9:
                (self.store / "LIVE.WRITER").unlink()

    def test_delete_marker_failure_retry_and_restart(self):
        with serve(compiler, writer, self.root) as (primary, _):
            startup(primary)
            for key in range(3, 6):
                one(primary, f"INSERT INTO data (c0,c1,c2) VALUES ({key},1,0)", None, None, "INSERT 0 1")
                self.replay.add(key, 0)
        with serve(compiler, reader, self.root) as (safe, _):
            startup(safe)
            for key, fault in enumerate(("K", "S", "E", "M", "A"), 1):
                statement = f"DELETE FROM data WHERE c0={key} AND c1=1"
                with self.subTest(fault=fault):
                    self.error(safe, statement, "25006")
                    old = self.expected()
                    self.failed_write(statement, fault)
                    self.replay.add(key, state=DELETED)
                    published = fault == "A"
                    self.assertEqual(self.mark.read_bytes(), self.expected() if published else old)
                    one(safe, "SELECT COUNT(*) FROM data", "count", [str(6 - key - published)], "SELECT 1")
                    with serve(compiler, writer, self.root) as (primary, _):
                        startup(primary)
                        self.assertEqual(self.mark.read_bytes(), self.expected())
                        one(primary, statement, None, None, "DELETE 1")
                        self.error(primary, f"UPDATE data SET c2=0 WHERE c0={key} AND c1=1", "40001")
                        self.error(primary, f"UPDATE data SET c2=0 WHERE c0={key} AND c1=2", "40001")
                        one(safe, "SELECT crank_lsn()", "crank_lsn", [str(5 + key)], "SELECT 1")
                        one(safe, "SELECT COUNT(*) FROM data", "count", [str(5 - key)], "SELECT 1")
                        self.assertEqual(self.mark.read_bytes(), self.expected())
        with serve(compiler, reader, self.root) as (safe, _):
            startup(safe)
            one(safe, "SELECT COUNT(*) FROM data AT LEAST LSN 10", "count", ["0"], "SELECT 1")
            one(safe, "SELECT SUM(c2) FROM data", "sum", [None], "SELECT 1")

    def test_failed_barriers_do_not_ack_and_restart_adopts_complete_prefix(self):
        with serve(compiler, writer, self.root) as (peer, _):
            startup(peer)
        with serve(compiler, reader, self.root) as (safe, _):
            startup(safe)
            for i, fault in enumerate(("K", "S", "E", "M", "A"), 1):
                statement = f"UPDATE data SET c2={i} WHERE c0=1 AND c1={i}"
                old = self.expected()
                with self.subTest(fault=fault):
                    self.failed_write(statement, fault)
                    self.replay.add(1, i)
                    published = fault == "A"
                    self.assertEqual(self.mark.read_bytes(), self.expected() if published else old)
                    one(safe, "SELECT crank_lsn()", "crank_lsn", [str(i + 1 + published)], "SELECT 1")
                    with serve(compiler, writer, self.root) as (primary, _):
                        startup(primary)
                        self.assertEqual(self.mark.read_bytes(), self.expected())
                        one(primary, statement, None, None, "UPDATE 1")
                        one(safe, "SELECT crank_lsn()", "crank_lsn", [str(i + 2)], "SELECT 1")
                        one(safe, "SELECT SUM(c2) FROM data", "sum", [str(i)], "SELECT 1")

    def test_read_only_grants_rewind_and_resealed_history(self):
        with serve(compiler, writer, self.root) as (primary, _):
            startup(primary)
            old = self.mark.read_bytes()
            one(primary, "UPDATE data SET c2=11 WHERE c0=1 AND c1=1", None, None, "UPDATE 1")
            self.replay.add(1, 11)
            one(primary, "UPDATE data SET c2=12 WHERE c0=1 AND c1=2", None, None, "UPDATE 1")
            self.replay.add(1, 12)
            one(primary, "INSERT INTO data (c0,c1,c2) VALUES (9,1,7)", None, None, "INSERT 0 1")
            self.replay.add(9, 7)
        current = self.mark.read_bytes()
        self.assertEqual(current, self.expected())
        with serve(compiler, reader, self.root) as (peer, _):
            startup(peer)
            self.error(peer, "UPDATE data SET c2=2 WHERE c0=1 AND c1=3", "25006")
            one(peer, "SELECT COUNT(*) FROM data", "count", ["3"], "SELECT 1")
            for bad in (old, current[:-1], bytes(56)):
                self.mark.write_bytes(bad)
                self.error(peer, "SELECT SUM(c2) FROM data", "58030")
            self.mark.unlink()
            self.error(peer, "SELECT crank_lsn()", "58030")
            self.assertFalse(self.mark.exists())
            self.mark.write_bytes(current)
            one(peer, "SELECT SUM(c2) FROM data", "sum", ["19"], "SELECT 1")
        # A fresh process sees a self-consistent WAL with identical current
        # winners. The watermark also covers superseded values.
        body = bytearray(self.head.read_bytes()[:-8])
        body[40 + 24] ^= 1
        self.head.write_bytes(body + WORD.pack(fnv64(body)))
        self.rejected(reader)
        self.rejected(writer)
        self.assertEqual(self.mark.read_bytes(), current)

    def test_missing_marker_blocks_cached_ack_and_corruption_blocks_recovery(self):
        update = "UPDATE data SET c2=11 WHERE c0=1 AND c1=1"
        children = []
        with self.assertRaisesRegex(RuntimeError, "^server exited with 3$"):
            with serve(compiler, writer, self.root, on_start=children.append) as (primary, _):
                startup(primary)
                one(primary, update, None, None, "UPDATE 1")
                head = self.head.read_bytes()
                mark = self.mark.read_bytes()
                self.mark.unlink()
                with self.assertRaises(EOFError):
                    query(primary, update)
                # EOF can precede process exit. Do not let teardown send SIGTERM.
                self.assertEqual(children[0].wait(timeout=10), 3)
        self.assertEqual(self.head.read_bytes(), head)
        self.rejected(reader)
        # A self-checksummed but foreign store binding must not be repaired.
        foreign = bytearray(mark[:-8])
        foreign[8] ^= 1
        self.mark.write_bytes(foreign + WORD.pack(fnv64(foreign)))
        self.rejected(reader)
        self.rejected(writer)
        self.assertEqual(self.head.read_bytes(), head)

    def test_visible_writer_cannot_advance_durable_reader(self):
        with serve(compiler, writer, self.root) as (primary, _):
            startup(primary)
        original = self.mark.read_bytes()
        with serve(compiler, normal, self.root) as (primary, _):
            startup(primary)
            one(primary, "UPDATE data SET c2=9 WHERE c0=2 AND c1=1", None, None, "UPDATE 1")
        self.assertEqual(self.mark.read_bytes(), original)
        with serve(compiler, reader, self.root) as (safe, _):
            startup(safe)
            one(safe, "SELECT c2 FROM data WHERE c0=2", "c2", [None], "SELECT 1")
            self.error(safe, "SELECT COUNT(*) FROM data AT LEAST LSN 3", "40001")
            with serve(compiler, writer, self.root) as (primary, _):
                startup(primary)
                one(safe, "SELECT SUM(c2) FROM data", "sum", ["19"], "SELECT 1")


if __name__ == "__main__":
    from resident import serve
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("build", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    out = args.build.resolve()
    reader = out / "pg_durable_reader/program"
    writer = out / "pg_durable_runs/program"
    gate = writer.with_name("gate")
    visible = out / "pg_live_reader/program"
    normal = out / "pg_live_runs/program"
    initializer = out / "live_runs_init/program"
    native_main(argv=[__file__])
