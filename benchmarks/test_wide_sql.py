# SPDX-License-Identifier: Apache-2.0
"""Check wide SQL over real pgwire against independently encoded CBJ2 histories."""

import argparse
import os
from pathlib import Path
import select
import signal
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


INSERT = "INSERT INTO data (c0,c1,c1499,c2,c890,c1420) VALUES (0,1,99,20,7,10)"
UPDATE = "UPDATE data SET c1420=11,c1499=0 WHERE c0=0 AND c1=1"


def record(sequence, key, version, changes, base=None):
    cells = list(VALUES.unpack_from(base, HEADER.size)) if base else [0] * WIDTH
    cells[:2] = key, version
    for column, value in changes.items():
        cells[column] = value
    return HEADER.pack(b"CBU1", WIDTH, 0, 1, sequence) + VALUES.pack(*cells)


@unittest.skipUnless(__name__ == "__main__", "needs native wide pgwire server and sync gate")
class WideSQL(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-wide-sql-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.log = self.store / "j0000000000000001"

    def high(self, peer, expected):
        one(peer, "SELECT crank_lsn()", "crank_lsn", [str(expected)], "SELECT 1")

    def error(self, peer, sql, code):
        messages = query(peer, sql)
        self.assertEqual([tag for tag, _ in messages], [b"E", b"Z"], sql)
        self.assertEqual(decode_error(messages[0][1])["C"], code, sql)

    def test_sparse_changes_retries_and_restart(self):
        first = record(1, 0, 1, {1499: 99, 2: 20, 890: 7, 1420: 10})
        second = record(2, 0, 2, {1420: 11, 1499: 0}, first)
        third = record(3, 3, 1, {890: 7, 1420: 14})
        history = b"".join(group(i, [row]) for i, row in enumerate((first, second, third), 1))
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.high(peer, 0)
            one(peer, INSERT, "", None, "INSERT 0 1")
            one(peer, INSERT, "", None, "INSERT 0 1")
            self.error(peer, INSERT.replace(",99,", ",98,"), "40001")
            one(peer, UPDATE, "", None, "UPDATE 1")
            one(peer, "INSERT INTO data(c0,c1,c890,c1420) VALUES(3,1,7,14)", "", None, "INSERT 0 1")
            self.high(peer, 3)
            self.assertTrue(self.log.read_bytes() == history, "committed CBJ2 frames differ at ACK")
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            one(peer, UPDATE, "", None, "UPDATE 1")
            self.error(peer, UPDATE.replace("1499=0", "1499=1"), "40001")
            self.error(peer, INSERT, "40001")
            self.error(peer, UPDATE.replace("c1=1", "c1=3"), "40001")
            self.error(peer, UPDATE.replace("c0=0", "c0=1"), "40001")
            self.high(peer, 3)
            self.error(peer, "SELECT c2 FROM data AT LEAST LSN 4", "40001")
            for column, values in ((1, [2, 1]), (2, [20, 0]), (890, [7, 7]), (1420, [11, 14]), (1499, [0, 0])):
                one(peer, f"SELECT c{column} FROM data AT LEAST LSN 3",
                    f"c{column}", list(map(str, values)), "SELECT 2")
            for expr, value in (("COUNT(*)", "2"), ("SUM(c1420)", "25"), ("AVG(c1420)", "12.5000000000000000")):
                sql = f"SELECT c890, {expr} FROM data GROUP BY c890 AT LEAST LSN 3"
                _, data, commands = rows(query(peer, sql))
                self.assertEqual((data, commands), ([["7", value]], ["SELECT 1"]))
        self.assertTrue(self.log.read_bytes() == history, "retry or conflict appended a row")

    def test_hidden_keys_and_unassigned_columns_survive_sparse_update(self):
        # Seed the online journal with dense CBU1 updates from outside SQL.
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.high(peer, 0)
        visible, hidden = dense(0, 1, 1), dense(4, 1, 2)
        original = group(1, [visible, hidden])
        self.log.write_bytes(original)
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.high(peer, 2)
            one(peer, "SELECT c0 FROM data", "c0", ["0"], "SELECT 1")
            one(peer, "SELECT COUNT(*) FROM data WHERE c0=4", "count", ["0"], "SELECT 1")
            self.error(peer, UPDATE.replace("c0=0", "c0=4"), "42501")
            one(peer, UPDATE, "", None, "UPDATE 1")
            self.high(peer, 3)
            _, data, _ = rows(query(peer, "SELECT c1499, SUM(c1420) FROM data GROUP BY c1499"))
            self.assertEqual(data, [["0", "11"]])
        expected = record(3, 0, 2, {1420: 11, 1499: 0}, visible)
        self.assertTrue(self.log.read_bytes() == original + group(3, [expected]),
                        "sparse SQL changed other cells or rows")

    def test_denied_and_malformed_statements_have_no_partial_effect(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            one(peer, INSERT, "", None, "INSERT 0 1")
            before = self.log.read_bytes()
            for sql in ("SELECT c3 FROM data", "SELECT COUNT(*) FROM data WHERE c3=0",
                        "SELECT c3, SUM(c2) FROM data GROUP BY c3",
                        "SELECT c2, AVG(c3) FROM data GROUP BY c2",
                        "INSERT INTO data(c0,c1,c2,c3) VALUES(1,1,7,8)",
                        "INSERT INTO data(c0,c1,c2) VALUES(4,1,7)",
                        "UPDATE data SET c890=8,c3=1 WHERE c0=0 AND c1=1"):
                self.error(peer, sql, "42501")
            for assignment, code in (("c890=8,c890=9", "42601"), ("c2=1,c1=2", "42601"),
                                     ("c2=1,c1500=2", "42703"), ("c2=1,c890=18446744073709551616", "22003")):
                self.error(peer, f"UPDATE data SET {assignment} WHERE c0=0 AND c1=1", code)
            self.error(peer, UPDATE + "\0ignored", "08P01")
            self.error(peer, UPDATE + "; SELECT c2 FROM data", "0A000")
            self.high(peer, 1)
            one(peer, "SELECT c890 FROM data", "c890", ["7"], "SELECT 1")
            self.assertTrue(self.log.read_bytes() == before, "invalid mutation changed the journal")
            one(peer, UPDATE, "", None, "UPDATE 1")
            self.high(peer, 2)

    def test_bigint_overflow_returns_only_error_and_keeps_session_usable(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            one(peer, "SELECT SUM(c1420) FROM data", "sum", [None], "SELECT 1")
            one(peer, INSERT, "", None, "INSERT 0 1")
            maximum = 2**63 - 1
            one(peer, f"INSERT INTO data(c0,c1,c890,c1420) VALUES(1,1,7,{maximum})", "", None, "INSERT 0 1")
            self.error(peer, "SELECT SUM(c1420) FROM data", "22003")
            self.error(peer, "SELECT c890, SUM(c1420) FROM data GROUP BY c890", "22003")
            one(peer, f"UPDATE data SET c1420={maximum + 1} WHERE c0=1 AND c1=1", "", None, "UPDATE 1")
            # The first key is readable. A later out-of-range value must
            # suppress its description and data as well as command completion.
            self.error(peer, "SELECT c1420 FROM data", "22003")
            one(peer, "SELECT c1420 FROM data LIMIT 1", "c1420", ["10"], "SELECT 1")
            self.high(peer, 3)

    def test_reader_and_completion_wait_for_durable_group(self):
        children = []
        with patch.dict(os.environ, CB_GENERATION_FAULT="SP"), serve(
                compiler, server.with_name("gate"), self.root, on_start=children.append
        ) as (writer, _), connect(writer) as reader:
            startup(writer)
            startup(reader)
            writer.sendall(packet(b"Q", INSERT.encode() + b"\0"))
            child = children[0]
            try:
                wait_stopped(child)
                reader.sendall(packet(b"Q", b"SELECT c1499 FROM data WHERE c1420=10 AT LEAST LSN 1\0"))
                self.assertFalse(select.select([writer, reader], [], [], 0.1)[0])
            finally:
                if child.poll() is None:
                    child.send_signal(signal.SIGCONT)
            self.assertEqual(cycle(writer), [(b"C", b"INSERT 0 1\0"), (b"Z", b"I")])
            self.assertEqual(rows(cycle(reader))[1:], ([["99"]], ["SELECT 1"]))
            self.high(reader, 1)

    def test_competing_changes_recover_one_complete_winner_after_kill(self):
        children = []
        updates = (UPDATE, "UPDATE data SET c1420=12,c1499=500 WHERE c0=0 AND c1=1")
        with self.assertRaisesRegex(RuntimeError, "server exited with -9$"):
            with serve(compiler, server, self.root, on_start=children.append) as (left, _), connect(left) as right:
                startup(left)
                startup(right)
                one(left, INSERT, "", None, "INSERT 0 1")
                for peer, sql in zip((left, right), updates):
                    peer.sendall(packet(b"Q", sql.encode() + b"\0"))
                replies = [cycle(left), cycle(right)]
                success = [(b"C", b"UPDATE 1\0"), (b"Z", b"I")]
                self.assertEqual(replies.count(success), 1)
                winner = replies.index(success)
                failed = replies[1 - winner]
                self.assertEqual([tag for tag, _ in failed], [b"E", b"Z"])
                self.assertEqual(decode_error(failed[0][1])["C"], "40001")
                children[0].kill()
                self.assertEqual(children[0].wait(timeout=10), -signal.SIGKILL)
        # This isolated fixture has confirmed its only writer is dead.
        (self.store / "VERSIONS.WRITER").unlink()
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.high(peer, 2)
            price, flag = ((11, 0), (12, 500))[winner]
            one(peer, f"SELECT c1499 FROM data WHERE c1420={price}", "c1499", [str(flag)], "SELECT 1")
            one(peer, updates[winner], "", None, "UPDATE 1")
            self.error(peer, updates[1 - winner], "40001")
            self.high(peer, 2)

    def test_recovery_refuses_corrupt_torn_and_noncontiguous_versions(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            one(peer, INSERT, "", None, "INSERT 0 1")
            prefix = self.log.read_bytes()
            one(peer, UPDATE, "", None, "UPDATE 1")
        original = self.log.read_bytes()
        bad_version = prefix + group(2, [record(2, 0, 3, {1420: 11})])
        for bad in (original[:-1], flip(original, len(original) - 21), bad_version):
            self.log.write_bytes(bad)
            before = fingerprints(self.store)
            with self.assertRaisesRegex(RuntimeError, "server exited with 3$"):
                with serve(compiler, server, self.root, on_start=lambda child: child.wait(timeout=10)):
                    pass
            self.assertEqual(fingerprints(self.store), before)
        self.log.write_bytes(original)
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.high(peer, 2)
            one(peer, "SELECT c1420 FROM data", "c1420", ["11"], "SELECT 1")


if __name__ == "__main__":
    from resident import serve
    from test_generations import wait_stopped
    from test_journal import flip
    from test_journal64 import group
    from test_pg_current import cycle, decode_error, one, packet, query, rows, startup
    from test_rotation import fingerprints
    from test_updates import HEADER, VALUES, WIDTH, connect, packet as dense
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("server", type=Path)
    args = parser.parse_args()
    compiler, server = args.compiler.resolve(), args.server.resolve()
    native_main(argv=[__file__])
