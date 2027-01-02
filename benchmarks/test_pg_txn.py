# SPDX-License-Identifier: Apache-2.0
"""Check SQL transaction isolation and publication against the Row disk format."""

import argparse
from pathlib import Path
import signal
import struct
from tempfile import TemporaryDirectory
import unittest


def insert(key, value):
    return f"INSERT INTO data (c0,c1,c2) VALUES ({key},1,{value})"


def update(key, version, value):
    return f"UPDATE data SET c2={value} WHERE c0={key} AND c1={version}"


def batch(sequence, *pairs):
    return frame(sequence, sequence, [(key, value, False) for key, value in pairs])


@unittest.skipUnless(__name__ == "__main__", "needs native SQL transaction server")
class PgTxn(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-pg-txn-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = self.root / "store"
        self.store.mkdir()
        self.wal = self.store / "ROW.WAL"
        self.manifest = self.store / "ROW.MANIFEST"

    def exchange(self, peer, sql, status):
        # The ordinary simple-query helper expects idle after every statement.
        peer.sendall(packet(b"Q", sql.encode("ascii") + b"\0"))
        messages = []
        while True:
            tag, body = receive(peer)
            if tag == b"Z":
                self.assertEqual(body, status, sql)
                return messages
            messages.append((tag, body))

    def command(self, peer, sql, tag, status=b"T"):
        messages = self.exchange(peer, sql, status)
        self.assertEqual(messages, [(b"C", tag.encode("ascii") + b"\0")], sql)

    def error(self, peer, sql, code, status=b"E"):
        messages = self.exchange(peer, sql, status)
        self.assertEqual([tag for tag, _ in messages], [b"E"], sql)
        self.assertEqual(decode_error(messages[0][1])["C"], code, sql)

    def point(self, peer, key, version, value, status=b"I"):
        for column, expected in (("c1", version), ("c2", value)):
            sql = f"SELECT {column} FROM data WHERE c0={key}"
            description, data, tags = rows(self.exchange(peer, sql, status))
            self.assertEqual(description, [[(column, 0, 0, 20, 8, -1, 0)]])
            self.assertEqual(data, [] if expected is None else [[str(expected)]], sql)
            self.assertEqual(tags, [f"SELECT {len(data)}"])

    def history(self, *batches):
        expected = b"".join(batches)
        self.assertEqual(self.wal.read_bytes(), expected)
        head = struct.pack("<5Q", 0x314D4252, 1, len(expected), len(batches), checksum(expected))
        self.assertEqual(self.manifest.read_bytes(), head + struct.pack("<Q", checksum(head)))

    def seed(self, peer):
        self.command(peer, "BEGIN", "BEGIN")
        self.command(peer, insert(7, 30), "INSERT 0 1")
        self.command(peer, insert(127, 70), "INSERT 0 1")
        self.command(peer, "COMMIT", "COMMIT", b"I")
        self.history(batch(1, (7, 30), (127, 70)))

    def test_two_key_visibility_snapshot_and_restart(self):
        with serve(compiler, server, self.root) as (writer, _), connect(writer) as reader:
            startup(writer)
            startup(reader)
            self.seed(writer)
            self.command(reader, "BEGIN", "BEGIN")
            self.point(reader, 7, 1, 30, b"T")
            self.command(writer, "BEGIN", "BEGIN")
            self.command(writer, update(7, 1, 15), "UPDATE 1")
            self.point(writer, 7, 2, 15, b"T")
            self.point(reader, 7, 1, 30, b"T")
            self.command(writer, update(127, 1, 85), "UPDATE 1")
            self.point(writer, 127, 2, 85, b"T")
            self.history(batch(1, (7, 30), (127, 70)))
            self.command(writer, "COMMIT", "COMMIT", b"I")
            self.history(batch(1, (7, 30), (127, 70)), batch(2, (7, 15), (127, 85)))
            self.point(reader, 127, 1, 70, b"T")
            self.command(reader, "ROLLBACK", "ROLLBACK", b"I")
            self.point(reader, 7, 2, 15)
            self.point(reader, 127, 2, 85)
        with serve(compiler, server, self.root) as (reader, _):
            startup(reader)
            self.point(reader, 7, 2, 15)
            self.point(reader, 127, 2, 85)

    def test_conflicting_commit_does_not_publish_uncontended_key(self):
        with serve(compiler, server, self.root) as (loser, _), connect(loser) as winner:
            startup(loser)
            startup(winner)
            self.seed(loser)
            self.command(loser, "BEGIN", "BEGIN")
            self.command(loser, update(7, 1, 40), "UPDATE 1")
            self.command(loser, update(127, 1, 60), "UPDATE 1")
            self.command(winner, "BEGIN", "BEGIN")
            self.command(winner, update(127, 1, 69), "UPDATE 1")
            self.command(winner, "COMMIT", "COMMIT", b"I")
            self.error(loser, "COMMIT", "40001", b"I")
            self.point(loser, 7, 1, 30)
            self.point(loser, 127, 2, 69)
            self.history(batch(1, (7, 30), (127, 70)), batch(2, (127, 69)))

    def test_bad_second_statement_aborts_entire_transaction(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.seed(peer)
            self.error(peer, insert(0, 1), "25000", b"I")
            for sql, code in ((insert(128, 9), "42501"), ("SELECT c3 FROM data WHERE c0=7", "42501"),
                              (update(127, 2, 5), "40001"), (insert(0, 2), "40001")):
                with self.subTest(sql=sql):
                    self.command(peer, "BEGIN", "BEGIN")
                    self.command(peer, insert(0, 1), "INSERT 0 1")
                    self.error(peer, sql, code)
                    self.error(peer, "SELECT c2 FROM data WHERE c0=0", "25P02")
                    self.command(peer, "COMMIT", "ROLLBACK", b"I")
                    self.point(peer, 0, None, None)
                    self.history(batch(1, (7, 30), (127, 70)))

    def test_seventeenth_key_aborts_then_full_batch_commits(self):
        changes = [(key, key * 9) for key in range(16)]
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            for overflow in (True, False):
                self.command(peer, "BEGIN", "BEGIN")
                for key, value in changes:
                    self.command(peer, insert(key, value), "INSERT 0 1")
                if overflow:
                    self.error(peer, insert(16, 144), "54000")
                    self.command(peer, "ROLLBACK", "ROLLBACK", b"I")
                    self.point(peer, 15, None, None)
                else:
                    self.command(peer, "COMMIT", "COMMIT", b"I")
                    self.history(batch(1, *changes))
                    self.point(peer, 15, 1, 135)

    def test_rollback_and_disconnect_discard_staged_changes(self):
        # Keep the reader connected so each new writer must reuse one slot.
        with serve(compiler, server, self.root, places=2) as (reader, _):
            startup(reader)
            self.seed(reader)
            for explicit in (True, False):
                with connect(reader) as writer:
                    startup(writer)
                    self.command(writer, "BEGIN", "BEGIN")
                    self.command(writer, update(7, 1, 29), "UPDATE 1")
                    self.command(writer, insert(0, 1), "INSERT 0 1")
                    self.point(writer, 0, 1, 1, b"T")
                    self.point(reader, 7, 1, 30)
                    self.point(reader, 0, None, None)
                    if explicit:
                        self.command(writer, "ROLLBACK", "ROLLBACK", b"I")
                    else:
                        # Disconnect during COMMIT, before the final byte.
                        writer.sendall(packet(b"Q", b"COMMIT\0")[:-1])
                self.point(reader, 7, 1, 30)
                self.history(batch(1, (7, 30), (127, 70)))
                with connect(reader) as fresh:
                    startup(fresh)
                    self.point(fresh, 0, None, None)
        with serve(compiler, server, self.root) as (reader, _):
            startup(reader)
            self.point(reader, 7, 1, 30)
            self.point(reader, 0, None, None)

    def test_savepoint_error_recovery_exact_wal_and_restart(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.command(peer, "BEGIN", "BEGIN")
            self.command(peer, insert(1, 10), "INSERT 0 1")
            self.command(peer, "SaVePoInT _First1;", "SAVEPOINT")
            self.command(peer, insert(2, 20), "INSERT 0 1")
            self.command(peer, "SAVEPOINT later", "SAVEPOINT")
            self.command(peer, insert(3, 30), "INSERT 0 1")
            self.error(peer, insert(2, 40), "40001")
            self.error(peer, "RELEASE _first1", "25P02")
            self.error(peer, "SAVEPOINT more", "25P02")
            self.error(peer, "ROLLBACK TO missing", "3B001")
            self.command(peer, "ROLLBACK TO SAVEPOINT _FIRST1", "ROLLBACK")
            self.point(peer, 1, 1, 10, b"T")
            self.point(peer, 2, None, None, b"T")
            self.point(peer, 3, None, None, b"T")
            self.error(peer, "RELEASE later", "3B001")
            self.command(peer, "ROLLBACK TO _first1", "ROLLBACK")
            self.command(peer, insert(2, 42), "INSERT 0 1")
            self.command(peer, "RELEASE SAVEPOINT _first1;", "RELEASE")
            self.history()
            self.command(peer, "COMMIT", "COMMIT", b"I")
            self.history(batch(1, (1, 10), (2, 42)))
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.point(peer, 1, 1, 10)
            self.point(peer, 2, 1, 42)
            self.point(peer, 3, None, None)

    def test_savepoint_shadow_release_and_prefix_visibility(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.command(peer, "BEGIN", "BEGIN")
            self.command(peer, "SAVEPOINT s", "SAVEPOINT")
            self.command(peer, insert(1, 12), "INSERT 0 1")
            self.command(peer, "SAVEPOINT S", "SAVEPOINT")
            self.command(peer, insert(2, 23), "INSERT 0 1")
            self.command(peer, "ROLLBACK TO s", "ROLLBACK")
            self.point(peer, 1, 1, 12, b"T")
            self.point(peer, 2, None, None, b"T")
            self.command(peer, "SAVEPOINT deeper", "SAVEPOINT")
            self.command(peer, insert(3, 34), "INSERT 0 1")
            self.command(peer, "RELEASE s", "RELEASE")
            self.point(peer, 3, 1, 34, b"T")
            self.error(peer, "ROLLBACK TO deeper", "3B001")
            self.command(peer, "ROLLBACK TO S", "ROLLBACK")
            self.point(peer, 1, None, None, b"T")
            self.point(peer, 3, None, None, b"T")
            self.command(peer, "RELEASE s", "RELEASE")
            self.error(peer, "ROLLBACK TO s", "3B001")
            self.command(peer, "COMMIT", "ROLLBACK", b"I")
            self.history()

    def test_savepoint_bounds_and_syntax_leave_target_intact(self):
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            for sql in ("SAVEPOINT s", "ROLLBACK TO s", "RELEASE s"):
                self.error(peer, sql, "25000", b"I")
            self.command(peer, "BEGIN", "BEGIN")
            name = "a" * 63
            self.command(peer, "SAVEPOINT " + name, "SAVEPOINT")
            for sql in ("SAVEPOINT", "SAVEPOINT 1", "SAVEPOINT $1", "SAVEPOINT a; COMMIT",
                        "ROLLBACK TO", "ROLLBACK TO SAVEPOINT", "ROLLBACK TO a; COMMIT",
                        "RELEASE", 'RELEASE "a"', "RELEASE a;;"):
                self.error(peer, sql, "42601")
                self.command(peer, "ROLLBACK TO " + name, "ROLLBACK")
            self.error(peer, "SAVEPOINT " + name + "b", "42622")
            self.command(peer, "ROLLBACK TO " + name, "ROLLBACK")
            for i in range(15):
                self.command(peer, f"SAVEPOINT p{i}", "SAVEPOINT")
            self.error(peer, "SAVEPOINT excess", "54000")
            self.command(peer, "ROLLBACK TO p14", "ROLLBACK")
            self.command(peer, "RELEASE p14", "RELEASE")
            self.command(peer, "SAVEPOINT reused", "SAVEPOINT")
            for key in range(16):
                self.command(peer, insert(key, key), "INSERT 0 1")
            self.error(peer, insert(16, 16), "54000")
            self.command(peer, "ROLLBACK TO reused", "ROLLBACK")
            self.command(peer, insert(16, 16), "INSERT 0 1")
            self.command(peer, "COMMIT", "COMMIT", b"I")
            self.history(batch(1, (16, 16)))
            self.command(peer, "BEGIN", "BEGIN")
            self.error(peer, "ROLLBACK TO reused", "3B001")
            self.command(peer, "ROLLBACK", "ROLLBACK", b"I")

    def test_savepoint_keeps_begin_snapshot_and_conflict_check(self):
        with serve(compiler, server, self.root) as (peer, _), connect(peer) as other:
            startup(peer)
            startup(other)
            self.seed(peer)
            self.command(peer, "BEGIN", "BEGIN")
            self.command(peer, update(7, 1, 29), "UPDATE 1")
            self.command(peer, "SAVEPOINT s", "SAVEPOINT")
            self.command(peer, update(127, 1, 72), "UPDATE 1")
            self.command(other, "BEGIN", "BEGIN")
            self.command(other, update(127, 1, 80), "UPDATE 1")
            self.command(other, "COMMIT", "COMMIT", b"I")
            self.command(peer, "ROLLBACK TO s", "ROLLBACK")
            self.point(peer, 127, 1, 70, b"T")
            self.command(peer, update(127, 1, 90), "UPDATE 1")
            self.error(peer, "COMMIT", "40001", b"I")
            self.history(batch(1, (7, 30), (127, 70)), batch(2, (127, 80)))

    def test_savepoint_disconnect_clears_failed_session(self):
        with serve(compiler, server, self.root, places=2) as (peer, _):
            startup(peer)
            with connect(peer) as writer:
                startup(writer)
                self.command(writer, "BEGIN", "BEGIN")
                self.command(writer, insert(1, 10), "INSERT 0 1")
                self.command(writer, "SAVEPOINT hidden", "SAVEPOINT")
                self.error(writer, insert(128, 99), "42501")
                writer.sendall(packet(b"Q", b"ROLLBACK TO hidden\0")[:-1])
            self.point(peer, 1, None, None)
            with connect(peer) as fresh:
                startup(fresh)
                self.command(fresh, "BEGIN", "BEGIN")
                self.error(fresh, "ROLLBACK TO hidden", "3B001")
                self.command(fresh, "COMMIT", "ROLLBACK", b"I")
            self.history()

    def test_partial_wal_write_cannot_publish_first_change(self):
        # Linux limits only this child. Permit the frame header and one
        # complete change, then force EFBIG or SIGXFSZ on the remainder.
        first = batch(1, (7, 30), (127, 70))
        second = batch(2, (7, 20), (127, 80))
        cutoff = len(first) + 48 + 24
        children = []
        with self.assertRaisesRegex(RuntimeError, f"^server exited with (3|-{signal.SIGXFSZ})$"):
            with serve(compiler, server, self.root, on_start=children.append) as (peer, _):
                startup(peer)
                self.seed(peer)
                head = self.manifest.read_bytes()
                self.command(peer, "BEGIN", "BEGIN")
                self.command(peer, update(7, 1, 20), "UPDATE 1")
                self.command(peer, update(127, 1, 80), "UPDATE 1")
                child = children[0]
                resource.prlimit(child.pid, resource.RLIMIT_FSIZE, (cutoff, cutoff))
                peer.sendall(packet(b"Q", b"COMMIT\0"))
                reply = peer.recv(1)
                child.wait(timeout=10)
        self.assertEqual(reply, b"")
        self.assertEqual(self.wal.read_bytes(), (first + second)[:cutoff])
        self.assertEqual(self.manifest.read_bytes(), head)
        # Only the dead test child could have held this private marker.
        (self.store / "ROW.WRITER").unlink(missing_ok=True)
        with serve(compiler, server, self.root) as (peer, _):
            startup(peer)
            self.point(peer, 7, 1, 30)
            self.point(peer, 127, 1, 70)
            self.command(peer, "BEGIN", "BEGIN")
            self.command(peer, update(7, 1, 40), "UPDATE 1")
            self.command(peer, update(127, 1, 60), "UPDATE 1")
            self.command(peer, "COMMIT", "COMMIT", b"I")
            self.history(first, batch(2, (7, 40), (127, 60)))


if __name__ == "__main__":
    import resource
    from resident import serve
    from test_pg_current import decode_error, packet, receive, rows, startup
    from test_row import checksum, frame
    from test_updates import connect
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    server = args.generations.resolve() / "pg_txn" / "program"
    native_main(argv=[__file__])
